import json
import base64
import importlib
import io
import tempfile
from io import StringIO
from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest import mock

from django.apps import apps as django_apps
from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.storage import FileSystemStorage
from django.urls import reverse
from django.contrib.auth.models import User
from django.utils import timezone
from django.db import connection
from django.test.utils import CaptureQueriesContext

from .models import ActivityEvent, AiAction, AuditLog, CalendarEvent, ChannelReadState, ChatChannel, CheckIn, ChatMessage, ChatMessageReaction, DirectConversation, DirectConversationRead, DirectMessage, FollowUp, LookupValue, Membership, NotificationPreference, PersonalPlanner, PersonalTask, PlanBucket, Project, ProjectExpense, ProjectResource, ProjectStakeholder, PushSubscription, RiskIssue, SavedView, ScreenCapture, ScreenShareSession, Task, TaskAssignee, TaskAttachment, TaskChangeHistory, TaskCodeRegistry, TaskComment, TaskSubtask, TaskSupporter, TaskTemplate, UserProfile, WebhookDelivery, Workspace, WorkspaceDocument, WorkspaceDocumentComment, WorkspaceDocumentRevision, WorkspaceDocumentShare, WorkspaceFile, WorkspaceInvitation, WorkspaceNotification, WorkspaceSetting, WorkspaceWebhook, WorkShift
from . import cloud_storage
from .auth_views import AVATAR_DEFAULT_SIZE
from .automation import run_workspace_automation
from .ai_actions import (
    MAX_ACTION_BATCH,
    MAX_SNAPSHOT_TASKS,
    PrivacyBoundaryError,
    PrivacyRegistry,
)
from .document_text import DOCUMENT_MAX_CHARS, extract_document_text
from .views import create_notification, display_date, notification_deep_link
from .webhooks import drain_webhook_deliveries, notify_workspace_webhooks


def valid_png_bytes():
    from PIL import Image

    image_buffer = io.BytesIO()
    Image.new('RGB', (1, 1), 'white').save(image_buffer, format='PNG')
    return image_buffer.getvalue()


class TaskApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.user, role='owner')
        self.client.login(username='owner@example.com', password='secure-pass-123')

    def test_health_endpoint(self):
        response = self.client.get(reverse('health'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'ok')

    def test_create_list_update_and_delete_task(self):
        create_response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Prepare launch brief', 'project': 'Launch', 'bucket': 'This week'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(create_response.status_code, 201)
        task_id = create_response.json()['task']['id']

        list_response = self.client.get(reverse('task-list'))
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(len(list_response.json()['tasks']), 1)
        self.assertEqual(list_response.json()['tasks'][0]['workspace_id'], self.workspace.id)
        self.assertEqual(list_response.json()['tasks'][0]['bucket'], 'This week')

        update_response = self.client.patch(
            reverse('task-detail', args=[task_id]),
            data=json.dumps({'title': 'Prepare updated launch brief', 'description': 'Include the approved rollout notes.', 'status': 'in_progress'}),
            content_type='application/json',
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertEqual(update_response.json()['task']['status'], 'in_progress')
        self.assertEqual(update_response.json()['task']['title'], 'Prepare updated launch brief')
        self.assertEqual(update_response.json()['task']['description'], 'Include the approved rollout notes.')

        delete_response = self.client.delete(reverse('task-detail', args=[task_id]))
        self.assertEqual(delete_response.status_code, 200)
        self.assertEqual(Task.objects.get(id=task_id).state, 'archived')

    def test_create_requires_a_title(self):
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': '  '}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_create_task_validates_workspace_assignee_and_project(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Prepare brief', 'assignee_id': self.user.id, 'project_id': project.id, 'due_date': '2026-09-05'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(response.status_code, 201)
        task = Task.objects.get()
        self.assertEqual(task.assignee, self.user)
        self.assertEqual(task.project_ref, project)
        self.assertEqual(response.json()['task']['project_id'], project.id)
        self.assertEqual(response.json()['task']['project'], 'Launch')

    def test_create_task_inherits_scope_from_a_scoped_plan_bucket(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        PlanBucket.objects.create(workspace=self.workspace, project=project, name='Prototyping', position=0)
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Design the prototype', 'bucket': 'Prototyping'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(response.status_code, 201)
        task = Task.objects.get(id=response.json()['task']['id'])
        self.assertEqual(task.project_ref, project)
        self.assertEqual(response.json()['task']['project_id'], project.id)

    def test_create_task_rejects_a_bucket_from_another_project_scope(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        other_project = Project.objects.create(workspace=self.workspace, name='Support')
        PlanBucket.objects.create(workspace=self.workspace, project=project, name='Prototyping', position=0)
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Wrong scope', 'project_id': other_project.id, 'bucket': 'Prototyping'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Task.objects.filter(title='Wrong scope').exists())

    def test_task_priority_is_persisted_and_validated(self):
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Resolve launch blocker', 'priority': 'urgent'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(response.status_code, 201)
        task_id = response.json()['task']['id']
        self.assertEqual(response.json()['task']['priority'], 'urgent')

        update_response = self.client.patch(
            reverse('task-detail', args=[task_id]),
            data=json.dumps({'priority': 'high'}),
            content_type='application/json',
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertEqual(update_response.json()['task']['priority'], 'high')

        invalid_response = self.client.patch(
            reverse('task-detail', args=[task_id]),
            data=json.dumps({'priority': 'critical'}),
            content_type='application/json',
        )
        self.assertEqual(invalid_response.status_code, 400)

    def test_task_field_changes_record_activity_only_when_values_change(self):
        task = Task.objects.create(workspace=self.workspace, title='Prepare brief', priority='normal')

        first_update = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'priority': 'high', 'due_date': '2026-09-10'}),
            content_type='application/json',
        )
        self.assertEqual(first_update.status_code, 200)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='task_priority').count(), 1)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='task_due_date').count(), 1)

        second_update = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'priority': 'high', 'due_date': '2026-09-10'}),
            content_type='application/json',
        )
        self.assertEqual(second_update.status_code, 200)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='task_priority').count(), 1)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='task_due_date').count(), 1)

    def test_anonymous_users_cannot_read_tasks(self):
        self.client.logout()
        response = self.client.get(reverse('task-list'))
        self.assertEqual(response.status_code, 401)

    def test_task_comments_and_subtasks_are_scoped_and_editable(self):
        task_response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Prepare launch brief', 'bucket': 'Planning'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        task_id = task_response.json()['task']['id']

        comment_response = self.client.post(
            reverse('task-comment-list', args=[task_id]),
            data=json.dumps({'body': 'Please include the latest customer notes.'}),
            content_type='application/json',
        )
        self.assertEqual(comment_response.status_code, 201)
        self.assertEqual(self.client.get(reverse('task-comment-list', args=[task_id])).json()['comments'][0]['body'], 'Please include the latest customer notes.')

        subtask_response = self.client.post(
            reverse('task-subtask-list', args=[task_id]),
            data=json.dumps({'title': 'Add customer notes'}),
            content_type='application/json',
        )
        self.assertEqual(subtask_response.status_code, 201)
        subtask_id = subtask_response.json()['subtask']['id']
        update_response = self.client.patch(
            reverse('task-subtask-detail', args=[subtask_id]),
            data=json.dumps({'completed': True}),
            content_type='application/json',
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertTrue(update_response.json()['subtask']['completed'])
        delete_response = self.client.delete(reverse('task-subtask-detail', args=[subtask_id]))
        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(TaskSubtask.objects.filter(id=subtask_id).exists())

    def test_members_cannot_mutate_subtasks_on_unassigned_tasks(self):
        task = Task.objects.create(workspace=self.workspace, title='Owner task', assignee=self.user)
        subtask = TaskSubtask.objects.create(task=task, title='Owner subtask')
        teammate = User.objects.create_user(username='subtask-member@example.com', email='subtask-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(teammate)
        create_response = self.client.post(
            reverse('task-subtask-list', args=[task.id]),
            data=json.dumps({'title': 'Unauthorized subtask'}),
            content_type='application/json',
        )
        self.assertEqual(create_response.status_code, 403)
        update_response = self.client.patch(
            reverse('task-subtask-detail', args=[subtask.id]),
            data=json.dumps({'completed': True}),
            content_type='application/json',
        )
        self.assertEqual(update_response.status_code, 403)
        delete_response = self.client.delete(reverse('task-subtask-detail', args=[subtask.id]))
        self.assertEqual(delete_response.status_code, 403)

    def test_task_detail_rejects_invalid_bucket(self):
        task = Task.objects.create(workspace=self.workspace, title='Task')
        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'bucket': ''}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_task_detail_normalizes_null_optional_text(self):
        task = Task.objects.create(workspace=self.workspace, title='Task', description='Old description')
        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'description': None, 'assignee_name': None, 'project': None}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.description, '')
        self.assertEqual(task.assignee_name, '')
        self.assertEqual(task.project, '')

    def test_completing_recurring_task_creates_next_task(self):
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Daily standup', 'due_date': '2026-09-02', 'recurrence': 'daily'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        task_id = response.json()['task']['id']
        complete_response = self.client.patch(
            reverse('task-detail', args=[task_id]),
            data=json.dumps({'status': 'done'}),
            content_type='application/json',
        )
        self.assertEqual(complete_response.status_code, 200)
        next_task = Task.objects.exclude(id=task_id).get()
        self.assertEqual(next_task.title, 'Daily standup')
        self.assertEqual(next_task.due_date.isoformat(), '2026-09-03')
        self.assertEqual(next_task.recurrence, 'daily')

    def test_task_events_create_notifications_and_activity(self):
        teammate = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Review brief', 'assignee_id': teammate.id}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        task_id = response.json()['task']['id']
        self.assertEqual(response.json()['task']['assignee_name'], 'member@example.com')
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=teammate, kind='task_assigned').count(), 1)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='task_created').count(), 1)

        notification_response = self.client.get(reverse('notification-list', args=[self.workspace.id]))
        self.assertEqual(notification_response.status_code, 200)
        self.assertEqual(notification_response.json()['unread_count'], 0)
        self.client.force_login(teammate)
        notification_response = self.client.get(reverse('notification-list', args=[self.workspace.id]))
        self.assertEqual(notification_response.json()['unread_count'], 1)
        notification = notification_response.json()['notifications'][0]
        self.assertEqual(notification['target_type'], 'task')
        self.assertEqual(notification['target_id'], str(task_id))
        read_response = self.client.patch(reverse('notification-list', args=[self.workspace.id]), data=json.dumps({'notification_id': notification['id']}), content_type='application/json')
        self.assertEqual(read_response.status_code, 200)

    def test_notifications_carry_a_navigable_target_for_each_source(self):
        teammate = User.objects.create_user(username='teammate@example.com', email='teammate@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')

        follow_up_response = self.client.post(
            reverse('follow-up-list', args=[self.workspace.id]),
            data=json.dumps({'note': 'Confirm launch readiness', 'assigned_to': teammate.id}),
            content_type='application/json',
        )
        follow_up_id = follow_up_response.json()['follow_up']['id']
        follow_up_notification = WorkspaceNotification.objects.get(recipient=teammate, kind='follow_up_assigned')
        self.assertEqual(follow_up_notification.target_type, 'follow_up')
        self.assertEqual(follow_up_notification.target_id, str(follow_up_id))

        chat_response = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'launch', 'message': f'@{teammate.username.split("@")[0]} please review'}),
            content_type='application/json',
        )
        self.assertEqual(chat_response.status_code, 201)
        mention_notification = WorkspaceNotification.objects.get(recipient=teammate, kind='mention')
        self.assertEqual(mention_notification.target_type, 'chat_channel')
        self.assertEqual(mention_notification.target_id, 'launch')

    def test_direct_and_channel_messages_create_recipient_notifications(self):
        """Message notifications must reach the bell, not only activity history."""
        teammate = User.objects.create_user(username='chat-notify@example.com', email='chat-notify@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')

        channel_response = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'general', 'message': 'Please review the launch update.'}),
            content_type='application/json',
        )
        self.assertEqual(channel_response.status_code, 201)
        channel_notification = WorkspaceNotification.objects.get(recipient=teammate, kind='channel_message')
        self.assertEqual(channel_notification.target_type, 'chat_channel')
        self.assertEqual(channel_notification.target_id, 'general')

        conversation_response = self.client.post(
            reverse('direct-conversation-list', args=[self.workspace.id]),
            data=json.dumps({'participant_ids': [teammate.id]}),
            content_type='application/json',
        )
        self.assertEqual(conversation_response.status_code, 201)
        conversation_id = conversation_response.json()['conversation']['id']
        direct_response = self.client.post(
            reverse('direct-message-list', args=[conversation_id]),
            data=json.dumps({'message': 'Can you confirm the launch time?'}),
            content_type='application/json',
        )
        self.assertEqual(direct_response.status_code, 201)
        direct_notification = WorkspaceNotification.objects.get(recipient=teammate, kind='direct_message')
        self.assertEqual(direct_notification.target_type, 'direct_conversation')
        self.assertEqual(direct_notification.target_id, str(conversation_id))

        self.client.force_login(teammate)
        bell_response = self.client.get(reverse('notification-list', args=[self.workspace.id]))
        self.assertEqual(bell_response.status_code, 200)
        self.assertEqual(bell_response.json()['unread_count'], 2)

    def test_notification_history_is_paginated_in_pages_of_twenty(self):
        for index in range(23):
            WorkspaceNotification.objects.create(
                workspace=self.workspace,
                recipient=self.user,
                kind='task_status',
                title=f'Notification {index}',
            )

        first_page = self.client.get(reverse('notification-list', args=[self.workspace.id]))
        self.assertEqual(first_page.status_code, 200)
        self.assertEqual(len(first_page.json()['notifications']), 20)
        self.assertEqual(first_page.json()['pagination'], {
            'page': 1, 'page_size': 20, 'total_items': 23, 'total_pages': 2,
            'has_next': True, 'has_previous': False,
        })

        second_page = self.client.get(f"{reverse('notification-list', args=[self.workspace.id])}?page=2")
        self.assertEqual(second_page.status_code, 200)
        self.assertEqual(len(second_page.json()['notifications']), 3)
        self.assertEqual(second_page.json()['pagination']['page'], 2)
        self.assertTrue(second_page.json()['pagination']['has_previous'])
        self.assertFalse(second_page.json()['pagination']['has_next'])

    def test_reassigning_task_notifies_new_assignee(self):
        original_assignee = User.objects.create_user(username='first@example.com', email='first@example.com', password='secure-pass-123')
        new_assignee = User.objects.create_user(username='second@example.com', email='second@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=original_assignee, role='member')
        Membership.objects.create(workspace=self.workspace, user=new_assignee, role='member')
        task = Task.objects.create(workspace=self.workspace, title='Draft report', assignee=original_assignee)

        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'assignee_id': new_assignee.id}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=new_assignee, kind='task_assigned').count(), 1)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=original_assignee, kind='task_assigned').count(), 0)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='task_assigned').count(), 1)

    def test_task_status_activity_notifies_supporters_and_prior_commenters(self):
        assignee = User.objects.create_user(username='assignee@example.com', email='assignee@example.com', password='secure-pass-123')
        supporter = User.objects.create_user(username='supporter@example.com', email='supporter@example.com', password='secure-pass-123')
        commenter = User.objects.create_user(username='commenter@example.com', email='commenter@example.com', password='secure-pass-123')
        for member in (assignee, supporter, commenter):
            Membership.objects.create(workspace=self.workspace, user=member, role='member')
        task = Task.objects.create(workspace=self.workspace, title='Coordinate launch', assignee=assignee)
        TaskSupporter.objects.create(task=task, user=supporter, added_by=self.user)
        TaskComment.objects.create(task=task, author=commenter, body='I am tracking this.')

        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'status': 'in_progress'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        recipients = set(WorkspaceNotification.objects.filter(kind='task_status').values_list('recipient_id', flat=True))
        self.assertEqual(recipients, {assignee.id, supporter.id, commenter.id})
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.user, kind='task_status').count(), 0)

    def test_owner_can_create_and_read_plan_buckets(self):
        project = Project.objects.create(workspace=self.workspace, name='Atlas')
        create_response = self.client.post(
            reverse('plan-bucket-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Review queue', 'project_id': project.id}),
            content_type='application/json',
        )
        self.assertEqual(create_response.status_code, 201)
        self.assertEqual(create_response.json()['bucket']['name'], 'Review queue')
        list_response = self.client.get(reverse('plan-bucket-list', args=[self.workspace.id]), {'project_id': project.id})
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(list_response.json()['buckets'][0]['name'], 'Review queue')
        self.assertEqual(PlanBucket.objects.count(), 1)

    def test_owner_can_list_and_restore_archived_plan_buckets(self):
        active = PlanBucket.objects.create(workspace=self.workspace, name='Active', position=0)
        archived = PlanBucket.objects.create(workspace=self.workspace, name='Retired', position=1, is_active=False)

        active_response = self.client.get(reverse('plan-bucket-list', args=[self.workspace.id]))
        self.assertEqual(active_response.status_code, 200)
        self.assertEqual([bucket['id'] for bucket in active_response.json()['buckets']], [active.id])

        archived_response = self.client.get(reverse('plan-bucket-list', args=[self.workspace.id]) + '?archived=1')
        self.assertEqual(archived_response.status_code, 200)
        self.assertEqual([bucket['id'] for bucket in archived_response.json()['buckets']], [archived.id])
        self.assertFalse(archived_response.json()['buckets'][0]['is_active'])

        restore_response = self.client.patch(
            reverse('plan-bucket-detail', args=[self.workspace.id, archived.id]),
            data=json.dumps({'is_active': True}),
            content_type='application/json',
        )
        self.assertEqual(restore_response.status_code, 200, restore_response.content)
        archived.refresh_from_db()
        self.assertTrue(archived.is_active)

    def test_owner_can_persist_bucket_order(self):
        project = Project.objects.create(workspace=self.workspace, name='Atlas')
        first = PlanBucket.objects.create(workspace=self.workspace, project=project, name='First', position=0)
        second = PlanBucket.objects.create(workspace=self.workspace, project=project, name='Second', position=1)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [second.id, first.id], 'project_id': project.id}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual([bucket['id'] for bucket in response.json()['buckets']], [second.id, first.id])

    def test_owner_can_persist_unscoped_bucket_order(self):
        first = PlanBucket.objects.create(workspace=self.workspace, name='To do', position=0)
        second = PlanBucket.objects.create(workspace=self.workspace, name='Review', position=1)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [second.id, first.id]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([bucket['id'] for bucket in response.json()['buckets']], [second.id, first.id])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(second.position, 0)
        self.assertEqual(first.position, 1)

    def test_owner_can_materialise_and_reorder_the_default_backlog(self):
        second = PlanBucket.objects.create(workspace=self.workspace, name='Review', position=0)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [second.id, 'backlog']}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        returned = response.json()['buckets']
        self.assertEqual([bucket['name'] for bucket in returned], ['Review', 'Backlog'])
        backlog = PlanBucket.objects.get(workspace=self.workspace, name='Backlog')
        second.refresh_from_db()
        self.assertEqual(second.position, 0)
        self.assertEqual(backlog.position, 1)

    def test_owner_can_interleave_buckets_of_different_scopes(self):
        # Daily operations draws workspace lanes beside workstream ones, and the
        # sequence it shows is PlanBucket.position, one column for the whole
        # workspace. Numbering a single scope from zero cannot put a workstream
        # lane between two workspace lanes.
        workstream = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Support')
        ongoing = PlanBucket.objects.create(workspace=self.workspace, workstream=workstream, name='Ongoing', position=0)
        clock_in = PlanBucket.objects.create(workspace=self.workspace, name='Clock-in', position=1)
        done = PlanBucket.objects.create(workspace=self.workspace, name='Done', position=2)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [clock_in.id, ongoing.id, done.id], 'across_scopes': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            [bucket['id'] for bucket in response.json()['buckets']],
            [clock_in.id, ongoing.id, done.id],
        )
        for bucket, expected in ((clock_in, 0), (ongoing, 1), (done, 2)):
            bucket.refresh_from_db()
            self.assertEqual(bucket.position, expected)

    def test_a_cross_scope_order_leaves_boards_it_did_not_draw_alone(self):
        project = Project.objects.create(workspace=self.workspace, name='Atlas')
        design = PlanBucket.objects.create(workspace=self.workspace, project=project, name='Design', position=0)
        build = PlanBucket.objects.create(workspace=self.workspace, project=project, name='Build', position=1)
        clock_in = PlanBucket.objects.create(workspace=self.workspace, name='Clock-in', position=2)
        done = PlanBucket.objects.create(workspace=self.workspace, name='Done', position=3)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [done.id, clock_in.id], 'across_scopes': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        # The project board still reads Design then Build, wherever its lanes
        # now sit in the workspace-wide numbering.
        project_order = list(
            PlanBucket.objects.filter(workspace=self.workspace, project=project).values_list('id', flat=True)
        )
        self.assertEqual(project_order, [design.id, build.id])

    def test_a_cross_scope_order_rejects_a_bucket_from_another_workspace(self):
        other = Workspace.objects.create(name='Other Co', slug='other-co')
        outsider = PlanBucket.objects.create(workspace=other, name='Theirs', position=0)
        mine = PlanBucket.objects.create(workspace=self.workspace, name='Mine', position=0)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [outsider.id, mine.id], 'across_scopes': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        outsider.refresh_from_db()
        self.assertEqual(outsider.position, 0)

    def test_a_cross_scope_order_rejects_a_repeated_bucket(self):
        first = PlanBucket.objects.create(workspace=self.workspace, name='First', position=0)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [first.id, first.id], 'across_scopes': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_a_cross_scope_order_can_materialise_the_default_backlog(self):
        workstream = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Support')
        ongoing = PlanBucket.objects.create(workspace=self.workspace, workstream=workstream, name='Ongoing', position=0)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [ongoing.id, 'backlog'], 'across_scopes': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        backlog = PlanBucket.objects.get(workspace=self.workspace, name='Backlog', project__isnull=True, workstream__isnull=True)
        ongoing.refresh_from_db()
        self.assertEqual(ongoing.position, 0)
        self.assertEqual(backlog.position, 1)

    def test_a_cross_scope_order_materialises_a_legacy_lane(self):
        # A lane that exists only because a task names it has no row to carry a
        # position, so ordering the board has to create one first.
        Task.objects.create(workspace=self.workspace, title='Stray', bucket='Ongoing Tasks')
        clock_in = PlanBucket.objects.create(workspace=self.workspace, name='Clock-in', position=0)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [clock_in.id, 'legacy-Ongoing Tasks'], 'across_scopes': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        created = PlanBucket.objects.get(workspace=self.workspace, name='Ongoing Tasks')
        clock_in.refresh_from_db()
        self.assertEqual(clock_in.position, 0)
        self.assertEqual(created.position, 1)

    def test_a_cross_scope_order_rejects_an_empty_legacy_lane_name(self):
        clock_in = PlanBucket.objects.create(workspace=self.workspace, name='Clock-in', position=0)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [clock_in.id, 'legacy-'], 'across_scopes': True}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_owner_can_rename_a_plan_bucket(self):
        bucket = PlanBucket.objects.create(workspace=self.workspace, name='Later', position=1)
        response = self.client.patch(
            reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id]),
            data=json.dumps({'name': 'Next up'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['bucket']['name'], 'Next up')
        bucket.refresh_from_db()
        self.assertEqual(bucket.name, 'Next up')

    def test_renaming_a_bucket_into_another_scopes_name_is_allowed(self):
        # The name check used to span the whole workspace, so renaming a bucket
        # in one scope to a name that only existed in a different scope was
        # rejected for a conflict that the per scope uniqueness rule does not
        # have. The database constraint is on (workspace, project, workstream,
        # name), so a name only collides within its own scope.
        project = Project.objects.create(workspace=self.workspace, name='Atlas')
        project_bucket = PlanBucket.objects.create(workspace=self.workspace, project=project, name='Review queue', position=0)
        unscoped = PlanBucket.objects.create(workspace=self.workspace, name='Later', position=1)
        response = self.client.patch(
            reverse('plan-bucket-detail', args=[self.workspace.id, unscoped.id]),
            data=json.dumps({'name': 'Review queue'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        unscoped.refresh_from_db()
        self.assertEqual(unscoped.name, 'Review queue')
        project_bucket.refresh_from_db()
        self.assertEqual(project_bucket.name, 'Review queue')

    def test_renaming_a_bucket_still_rejects_a_name_in_the_same_scope(self):
        project = Project.objects.create(workspace=self.workspace, name='Atlas')
        PlanBucket.objects.create(workspace=self.workspace, project=project, name='Review queue', position=0)
        other = PlanBucket.objects.create(workspace=self.workspace, project=project, name='Later', position=1)
        response = self.client.patch(
            reverse('plan-bucket-detail', args=[self.workspace.id, other.id]),
            data=json.dumps({'name': 'Review queue'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 409)

    def test_owner_can_archive_a_plan_bucket(self):
        bucket = PlanBucket.objects.create(workspace=self.workspace, name='Retired', position=1)
        response = self.client.delete(reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['archived'], bucket.id)
        bucket.refresh_from_db()
        self.assertFalse(bucket.is_active)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='bucket_archived').count(), 1)

    def test_deleting_a_bucket_files_its_tasks_on_the_backlog(self):
        # Removing a bucket used to blank the bucket name on its tasks, and a task
        # whose bucket names nothing renders in no planner column at all.
        bucket = PlanBucket.objects.create(workspace=self.workspace, name='Prototyping', position=1)
        Task.objects.create(workspace=self.workspace, title='Design UI', bucket='Prototyping')
        Task.objects.create(workspace=self.workspace, title='Design copy', bucket='Prototyping')
        response = self.client.delete(reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id]) + '?permanent=1')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(PlanBucket.objects.filter(id=bucket.id).exists())
        self.assertEqual(list(Task.objects.values_list('bucket', flat=True)), ['Backlog', 'Backlog'])
        self.assertTrue(PlanBucket.objects.filter(workspace=self.workspace, name='Backlog', project__isnull=True, workstream__isnull=True).exists())

    def test_deleting_the_backlog_itself_leaves_its_tasks_on_a_backlog(self):
        backlog = PlanBucket.objects.create(workspace=self.workspace, name='Backlog', position=0)
        Task.objects.create(workspace=self.workspace, title='Unsorted', bucket='Backlog')
        response = self.client.delete(reverse('plan-bucket-detail', args=[self.workspace.id, backlog.id]) + '?permanent=1')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(PlanBucket.objects.filter(id=backlog.id).exists())
        self.assertEqual(Task.objects.get(title='Unsorted').bucket, 'Backlog')
        self.assertTrue(PlanBucket.objects.filter(workspace=self.workspace, name='Backlog', is_active=True).exists())

    def test_deleting_a_bucket_moves_its_tasks_to_the_chosen_destination(self):
        bucket = PlanBucket.objects.create(workspace=self.workspace, name='Prototyping', position=1)
        destination = PlanBucket.objects.create(workspace=self.workspace, name='Next up', position=2)
        Task.objects.create(workspace=self.workspace, title='Design UI', bucket='Prototyping')
        response = self.client.delete(reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id]) + f'?permanent=1&destination_bucket_id={destination.id}')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Task.objects.get(title='Design UI').bucket, 'Next up')

    def test_deleting_a_project_bucket_also_moves_its_tasks_that_carry_no_project(self):
        # Tasks created before the planner copied a bucket's project onto its task
        # have no project of their own, and they are still that bucket's tasks.
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        bucket = PlanBucket.objects.create(workspace=self.workspace, project=project, name='Prototyping', position=0)
        Task.objects.create(workspace=self.workspace, title='Design UI', bucket='Prototyping')
        response = self.client.delete(reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id]) + '?permanent=1')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Task.objects.get(title='Design UI').bucket, 'Backlog')

    def test_deleting_a_bucket_leaves_a_same_named_bucket_in_another_scope_alone(self):
        first = Project.objects.create(workspace=self.workspace, name='Launch')
        second = Project.objects.create(workspace=self.workspace, name='Support')
        doomed = PlanBucket.objects.create(workspace=self.workspace, project=first, name='Review queue', position=0)
        PlanBucket.objects.create(workspace=self.workspace, project=second, name='Review queue', position=0)
        Task.objects.create(workspace=self.workspace, title='Launch review', bucket='Review queue', project_ref=first)
        Task.objects.create(workspace=self.workspace, title='Support review', bucket='Review queue', project_ref=second)
        response = self.client.delete(reverse('plan-bucket-detail', args=[self.workspace.id, doomed.id]) + '?permanent=1')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Task.objects.get(title='Launch review').bucket, 'Backlog')
        self.assertEqual(Task.objects.get(title='Support review').bucket, 'Review queue')

    def test_renaming_a_bucket_takes_its_tasks_with_it(self):
        bucket = PlanBucket.objects.create(workspace=self.workspace, name='Later', position=1)
        Task.objects.create(workspace=self.workspace, title='Deferred', bucket='Later')
        response = self.client.patch(
            reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id]),
            data=json.dumps({'name': 'Next up'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Task.objects.get(title='Deferred').bucket, 'Next up')

    def test_renaming_a_project_bucket_takes_its_tasks_that_carry_no_project_with_it(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        bucket = PlanBucket.objects.create(workspace=self.workspace, project=project, name='Prototyping', position=0)
        Task.objects.create(workspace=self.workspace, title='Design UI', bucket='Prototyping')
        response = self.client.patch(
            reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id]),
            data=json.dumps({'name': 'Design'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Task.objects.get(title='Design UI').bucket, 'Design')

    def test_deleting_a_bucket_can_be_refused_a_destination_inside_a_different_scope(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        bucket = PlanBucket.objects.create(workspace=self.workspace, project=project, name='Prototyping', position=0)
        elsewhere = PlanBucket.objects.create(workspace=self.workspace, name='Next up', position=1)
        Task.objects.create(workspace=self.workspace, title='Design UI', bucket='Prototyping')
        response = self.client.delete(reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id]) + f'?permanent=1&destination_bucket_id={elsewhere.id}')
        self.assertEqual(response.status_code, 400)
        self.assertTrue(PlanBucket.objects.filter(id=bucket.id).exists())
        self.assertEqual(Task.objects.get(title='Design UI').bucket, 'Prototyping')

    def test_creating_a_task_in_a_missing_bucket_creates_the_bucket(self):
        # The bucket name is the only link between a task and its lane, so a name
        # no lane carries would file the task into no planner column at all -
        # which is how a workspace whose Backlog was deleted lost every task in it.
        self.assertFalse(PlanBucket.objects.filter(workspace=self.workspace).exists())
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Unsorted', 'bucket': 'Backlog'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(response.status_code, 201, response.content)
        bucket = PlanBucket.objects.get(workspace=self.workspace, name='Backlog')
        self.assertTrue(bucket.is_active)
        self.assertIsNone(bucket.project_id)
        self.assertIsNone(bucket.workstream_id)

    def test_creating_a_task_in_an_archived_bucket_revives_it(self):
        PlanBucket.objects.create(workspace=self.workspace, name='Backlog', position=0, is_active=False)
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Unsorted', 'bucket': 'Backlog'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(PlanBucket.objects.filter(workspace=self.workspace, name='Backlog', is_active=True).count(), 1)

    def test_moving_a_task_into_a_missing_bucket_creates_the_bucket(self):
        task = Task.objects.create(workspace=self.workspace, title='Design UI', bucket='Backlog')
        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'bucket': 'Next up'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(PlanBucket.objects.filter(workspace=self.workspace, name='Next up', is_active=True).exists())

    def test_restoring_buckets_gives_orphaned_tasks_a_lane_and_blank_names_a_backlog(self):
        # The repair that runs on deploy against a workspace already broken this
        # way: a deleted Backlog left its tasks naming a lane that is gone, and a
        # permanently deleted one blanked the name outright.
        migration = importlib.import_module('tasks.migrations.0066_restore_buckets_for_orphaned_tasks')
        Task.objects.create(workspace=self.workspace, title='Unsorted', bucket='Backlog')
        Task.objects.create(workspace=self.workspace, title='Blanked', bucket='')
        Task.objects.create(workspace=self.workspace, title='In a real lane', bucket='This week')
        PlanBucket.objects.create(workspace=self.workspace, name='This week', position=0)
        migration.restore_missing_buckets(django_apps, None)
        self.assertTrue(PlanBucket.objects.filter(workspace=self.workspace, name='Backlog', is_active=True).exists())
        self.assertEqual(Task.objects.get(title='Blanked').bucket, 'Backlog')
        # A lane that was already there is left as the user had it.
        self.assertEqual(PlanBucket.objects.filter(workspace=self.workspace, name='This week').count(), 1)

    def test_restoring_buckets_revives_an_archived_lane_instead_of_adding_another(self):
        migration = importlib.import_module('tasks.migrations.0066_restore_buckets_for_orphaned_tasks')
        PlanBucket.objects.create(workspace=self.workspace, name='Backlog', position=0, is_active=False)
        Task.objects.create(workspace=self.workspace, title='Unsorted', bucket='Backlog')
        migration.restore_missing_buckets(django_apps, None)
        self.assertEqual(PlanBucket.objects.filter(workspace=self.workspace, name='Backlog').count(), 1)
        self.assertTrue(PlanBucket.objects.get(workspace=self.workspace, name='Backlog').is_active)

    def test_plan_bucket_detail_rejects_unsupported_methods(self):
        # Guards the stacked-decorator regression that made PATCH and DELETE
        # unreachable: only the two documented methods may be accepted.
        bucket = PlanBucket.objects.create(workspace=self.workspace, name='Guarded', position=1)
        url = reverse('plan-bucket-detail', args=[self.workspace.id, bucket.id])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 405)

    def test_collection_endpoints_reject_unsupported_methods(self):
        # These two accepted any verb and fell through to their create branch,
        # so a DELETE or PUT silently created a record.
        template_response = self.client.delete(
            reverse('task-template-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'X', 'title': 'Y'}),
            content_type='application/json',
        )
        self.assertEqual(template_response.status_code, 405)
        self.assertEqual(TaskTemplate.objects.count(), 0)

        saved_view_response = self.client.put(
            reverse('saved-view-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'X'}),
            content_type='application/json',
        )
        self.assertEqual(saved_view_response.status_code, 405)
        self.assertEqual(SavedView.objects.count(), 0)

    def test_task_positions_can_be_reordered_and_moved_between_buckets(self):
        first = Task.objects.create(workspace=self.workspace, title='First', bucket='Backlog', position=0)
        second = Task.objects.create(workspace=self.workspace, title='Second', bucket='Backlog', position=1)
        third = Task.objects.create(workspace=self.workspace, title='Third', bucket='Doing', position=0)
        response = self.client.patch(
            reverse('task-reorder', args=[self.workspace.id]),
            data=json.dumps({'columns': [
                {'bucket': 'Backlog', 'task_ids': [second.id]},
                {'bucket': 'Doing', 'task_ids': [first.id, third.id]},
            ]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        third.refresh_from_db()
        self.assertEqual((second.bucket, second.position), ('Backlog', 0))
        self.assertEqual((first.bucket, first.position), ('Doing', 0))
        self.assertEqual((third.bucket, third.position), ('Doing', 1))

    def test_members_cannot_reorder_tasks_they_do_not_own(self):
        member = User.objects.create_user(username='planner-member@example.com', email='planner-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')
        owner_task = Task.objects.create(workspace=self.workspace, title='Owner task', assignee=self.user)
        self.client.force_login(member)
        response = self.client.patch(
            reverse('task-reorder', args=[self.workspace.id]),
            data=json.dumps({'columns': [{'bucket': 'Backlog', 'task_ids': [owner_task.id]}]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_members_cannot_reorder_workspace_buckets(self):
        member = User.objects.create_user(username='bucket-member@example.com', email='bucket-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')
        bucket = PlanBucket.objects.create(workspace=self.workspace, name='Restricted', position=0)
        self.client.force_login(member)
        response = self.client.patch(
            reverse('plan-bucket-reorder', args=[self.workspace.id]),
            data=json.dumps({'bucket_ids': [bucket.id]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_saved_views_are_persisted_and_scoped_to_the_user(self):
        create_response = self.client.post(
            reverse('saved-view-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Urgent launch work', 'filter': 'urgent', 'search': 'launch'}),
            content_type='application/json',
        )
        self.assertEqual(create_response.status_code, 201)
        view_id = create_response.json()['saved_view']['id']
        self.assertEqual(create_response.json()['saved_view']['search'], 'launch')

        update_response = self.client.post(
            reverse('saved-view-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Urgent launch work', 'filter': 'blocked', 'search': 'release'}),
            content_type='application/json',
        )
        self.assertEqual(update_response.status_code, 201)
        self.assertEqual(update_response.json()['saved_view']['id'], view_id)
        self.assertEqual(self.client.get(reverse('saved-view-list', args=[self.workspace.id])).json()['saved_views'][0]['filter'], 'blocked')

        teammate = User.objects.create_user(username='saved-view-member@example.com', email='saved-view-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(teammate)
        self.assertEqual(self.client.get(reverse('saved-view-list', args=[self.workspace.id])).json()['saved_views'], [])
        self.assertEqual(self.client.delete(reverse('saved-view-detail', args=[self.workspace.id, view_id])).status_code, 404)

    def test_profile_avatar_can_be_uploaded_replaced_and_removed(self):
        tiny_png = valid_png_bytes()
        upload = SimpleUploadedFile('face.png', tiny_png, content_type='image/png')
        response = self.client.post(reverse('auth-me-avatar'), data={'avatar': upload})
        self.assertEqual(response.status_code, 200)
        avatar_url = response.json()['avatar_url']
        self.assertEqual(avatar_url, f'/api/users/{self.user.id}/avatar/')
        self.assertEqual(self.client.get(reverse('auth-me')).json()['user']['avatar_url'], avatar_url)

        download_response = self.client.get(avatar_url)
        self.assertEqual(download_response.status_code, 200)
        from PIL import Image
        with Image.open(io.BytesIO(download_response.content)) as served_avatar:
            self.assertEqual(served_avatar.format, 'WEBP')
            self.assertEqual(served_avatar.size, (1, 1))

        replacement_buffer = io.BytesIO()
        Image.new('RGB', (1200, 800), 'white').save(replacement_buffer, format='PNG')
        replacement = SimpleUploadedFile(
            'face2.png',
            replacement_buffer.getvalue(),
            content_type='image/png',
        )
        replace_response = self.client.post(reverse('auth-me-avatar'), data={'avatar': replacement})
        self.assertEqual(replace_response.status_code, 200)
        replaced_download = self.client.get(avatar_url)
        with Image.open(io.BytesIO(replaced_download.content)) as served_avatar:
            self.assertEqual(served_avatar.format, 'WEBP')
            self.assertLessEqual(max(served_avatar.size), 512)

        oversized = SimpleUploadedFile('huge.png', b'0' * (5 * 1024 * 1024 + 1), content_type='image/png')
        rejected_response = self.client.post(reverse('auth-me-avatar'), data={'avatar': oversized})
        self.assertEqual(rejected_response.status_code, 400)

        wrong_type = SimpleUploadedFile('notes.txt', b'not an image', content_type='text/plain')
        rejected_type_response = self.client.post(reverse('auth-me-avatar'), data={'avatar': wrong_type})
        self.assertEqual(rejected_type_response.status_code, 400)

        broken_png = bytes.fromhex(
            '89504e470d0a1a0a0000000d4948445200000001000000010802000000907753'
            'de0000000c4944415478da6360606060000000050001a5f645400000000049454e44ae426082'
        )
        malformed = SimpleUploadedFile('broken.png', broken_png, content_type='image/png')
        malformed_response = self.client.post(reverse('auth-me-avatar'), data={'avatar': malformed})
        self.assertEqual(malformed_response.status_code, 400)
        self.assertIn('not a valid', malformed_response.json()['error'])
        self.assertEqual(self.client.get(avatar_url).status_code, 200)

        image_buffer = io.BytesIO()
        Image.new('RGB', (8193, 1), 'white').save(image_buffer, format='PNG')
        oversized_dimensions = SimpleUploadedFile(
            'wide.png',
            image_buffer.getvalue(),
            content_type='image/png',
        )
        dimensions_response = self.client.post(reverse('auth-me-avatar'), data={'avatar': oversized_dimensions})
        self.assertEqual(dimensions_response.status_code, 400)
        self.assertIn('dimensions are too large', dimensions_response.json()['error'])

        delete_response = self.client.delete(reverse('auth-me-avatar'))
        self.assertEqual(delete_response.status_code, 200)
        self.assertEqual(delete_response.json()['avatar_url'], '')
        self.assertEqual(self.client.get(avatar_url).status_code, 404)

    def test_avatar_download_cannot_reach_an_account_outside_your_workspaces(self):
        tiny_png = valid_png_bytes()

        def with_avatar(user):
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.avatar = SimpleUploadedFile('face.png', tiny_png, content_type='image/png')
            profile.save(update_fields=['avatar', 'updated_at'])
            return user

        # A user id is global, so the route only proves the caller is logged in.
        # It must still refuse to serve the photo of someone they share no
        # workspace with, while keeping teammates and your own photo reachable.
        stranger = with_avatar(User.objects.create_user(username='stranger@example.com', email='stranger@example.com', password='secure-pass-123'))
        stranger_workspace = Workspace.objects.create(name='Elsewhere', slug='elsewhere')
        Membership.objects.create(workspace=stranger_workspace, user=stranger, role='owner')

        teammate = with_avatar(User.objects.create_user(username='avatar-mate@example.com', email='avatar-mate@example.com', password='secure-pass-123'))
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        with_avatar(self.user)

        self.assertEqual(self.client.get(reverse('user-avatar-download', args=[self.user.id])).status_code, 200)
        self.assertEqual(self.client.get(reverse('user-avatar-download', args=[teammate.id])).status_code, 200)
        self.assertEqual(self.client.get(reverse('user-avatar-download', args=[stranger.id])).status_code, 404)

    def test_presence_can_be_set_and_is_visible_to_teammates(self):
        teammate = User.objects.create_user(username='presence-teammate@example.com', email='presence-teammate@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')

        response = self.client.patch(reverse('auth-me-presence'), data=json.dumps({'presence': 'busy'}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['presence'], 'busy')

        rejected_response = self.client.patch(reverse('auth-me-presence'), data=json.dumps({'presence': 'unstoppable'}), content_type='application/json')
        self.assertEqual(rejected_response.status_code, 400)

        members_response = self.client.get(reverse('member-list', args=[self.workspace.id]))
        owner_member = next(member for member in members_response.json()['members'] if member['id'] == self.user.id)
        self.assertEqual(owner_member['presence'], 'busy')
        teammate_member = next(member for member in members_response.json()['members'] if member['id'] == teammate.id)
        self.assertEqual(teammate_member['presence'], 'available')

    def test_owner_can_set_member_daily_hours_and_working_days(self):
        teammate = User.objects.create_user(username='hours-teammate@example.com', email='hours-teammate@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')

        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, teammate.id]),
            data=json.dumps({'daily_capacity_minutes': 450, 'working_days': [0, 1, 2, 3]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['member']['daily_capacity_minutes'], 450)
        self.assertEqual(response.json()['member']['working_days'], [0, 1, 2, 3])
        self.assertEqual(response.json()['member']['weekly_capacity_minutes'], 1800)

        member = Membership.objects.get(workspace=self.workspace, user=teammate)
        self.assertEqual(member.daily_capacity_minutes, 450)
        self.assertEqual(member.working_days, [0, 1, 2, 3])
        self.assertEqual(member.weekly_capacity_minutes, 1800)

        invalid = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, teammate.id]),
            data=json.dumps({'daily_capacity_minutes': 1441}),
            content_type='application/json',
        )
        self.assertEqual(invalid.status_code, 400)

        duplicate_days = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, teammate.id]),
            data=json.dumps({'working_days': [0, 0, 1]}),
            content_type='application/json',
        )
        self.assertEqual(duplicate_days.status_code, 400)

        out_of_range_days = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, teammate.id]),
            data=json.dumps({'working_days': [0, 7]}),
            content_type='application/json',
        )
        self.assertEqual(out_of_range_days.status_code, 400)

        no_working_days = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, teammate.id]),
            data=json.dumps({'working_days': []}),
            content_type='application/json',
        )
        self.assertEqual(no_working_days.status_code, 200, no_working_days.content)
        self.assertEqual(no_working_days.json()['member']['weekly_capacity_minutes'], 0)

        weekly_is_derived = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, teammate.id]),
            data=json.dumps({'weekly_capacity_minutes': 1000}),
            content_type='application/json',
        )
        self.assertEqual(weekly_is_derived.status_code, 400)

    def test_manager_can_set_a_regular_members_working_hours(self):
        manager = User.objects.create_user(username='hours-manager@example.com', email='hours-manager@example.com', password='secure-pass-123')
        teammate = User.objects.create_user(username='hours-member@example.com', email='hours-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(manager)

        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, teammate.id]),
            data=json.dumps({'daily_capacity_minutes': 420, 'working_days': [0, 1, 2, 3, 4]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['member']['daily_capacity_minutes'], 420)
        self.assertEqual(response.json()['member']['working_days'], [0, 1, 2, 3, 4])
        self.assertEqual(response.json()['member']['weekly_capacity_minutes'], 2100)

    def test_last_seen_is_stamped_on_request_and_throttled_within_the_window(self):
        from django.core.cache import cache

        from .middleware import LastSeenMiddleware
        from .models import UserProfile

        cache.delete(LastSeenMiddleware.cache_key(self.user.pk))
        UserProfile.objects.filter(user=self.user).update(last_seen_at=None)

        self.client.get(reverse('member-list', args=[self.workspace.id]))
        first_seen = UserProfile.objects.get(user=self.user).last_seen_at
        self.assertIsNotNone(first_seen)

        # A second request inside the refresh window must not write again: the
        # throttle is what keeps this middleware off the per-request query path.
        UserProfile.objects.filter(user=self.user).update(last_seen_at=None)
        self.client.get(reverse('member-list', args=[self.workspace.id]))
        self.assertIsNone(UserProfile.objects.get(user=self.user).last_seen_at)

        # Once the window lapses, the next request stamps again.
        cache.delete(LastSeenMiddleware.cache_key(self.user.pk))
        self.client.get(reverse('member-list', args=[self.workspace.id]))
        self.assertIsNotNone(UserProfile.objects.get(user=self.user).last_seen_at)

    def test_last_seen_costs_no_queries_once_throttled(self):
        """It runs on every request, so the steady-state path must not touch the database."""
        from .middleware import LastSeenMiddleware

        url = reverse('member-list', args=[self.workspace.id])
        self.client.get(url)  # warm the throttle
        with CaptureQueriesContext(connection) as captured:
            self.client.get(url)
        # This endpoint legitimately reads UserProfile to serialize presence, so
        # look for the stamping write specifically, not any mention of the table.
        writes = [
            query['sql'] for query in captured.captured_queries
            if 'tasks_userprofile' in query['sql'].lower()
            and query['sql'].lstrip().upper().startswith(('UPDATE', 'INSERT'))
        ]
        self.assertEqual(writes, [], 'throttled requests must not write last_seen_at')
        self.assertGreater(LastSeenMiddleware.REFRESH_AFTER.total_seconds(), 0)

    def test_last_seen_is_exposed_to_teammates_and_blank_before_first_visit(self):
        from django.core.cache import cache

        from .middleware import LastSeenMiddleware

        teammate = User.objects.create_user(username='seen-teammate@example.com', email='seen-teammate@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')

        # The throttle lives in the process-wide cache, which Django does not
        # reset between tests, so clear it rather than depend on test order.
        cache.delete(LastSeenMiddleware.cache_key(self.user.pk))
        members = self.client.get(reverse('member-list', args=[self.workspace.id])).json()['members']
        owner_member = next(member for member in members if member['id'] == self.user.id)
        teammate_member = next(member for member in members if member['id'] == teammate.id)
        # The requester was just stamped by the middleware; the teammate has
        # never made a request, so the field is blank rather than absent.
        self.assertTrue(owner_member['last_seen_at'])
        self.assertEqual(teammate_member['last_seen_at'], '')

    def test_last_seen_is_not_stamped_for_anonymous_requests(self):
        from .models import UserProfile

        UserProfile.objects.filter(user=self.user).update(last_seen_at=None)
        self.client.logout()
        self.client.get(reverse('member-list', args=[self.workspace.id]))
        self.assertIsNone(UserProfile.objects.filter(user=self.user).values_list('last_seen_at', flat=True).first())

    def test_notification_preferences_default_to_enabled_and_can_be_updated(self):
        response = self.client.get(reverse('notification-preference-detail', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['preferences'], {'mentions': True, 'direct_messages': True, 'channel_messages': True, 'task_updates': True, 'calendar_reminders': True, 'notification_sound': True, 'notification_sound_name': 'chime', 'notification_volume': 70, 'manager_activity': True, 'quiet_start': None, 'quiet_end': None, 'quiet_timezone': 'UTC', 'reminders_snoozed_until': None})

        update_response = self.client.patch(
            reverse('notification-preference-detail', args=[self.workspace.id]),
            data=json.dumps({'task_updates': False, 'notification_sound': False, 'notification_sound_name': 'bell', 'notification_volume': 35}),
            content_type='application/json',
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertFalse(update_response.json()['preferences']['task_updates'])
        self.assertFalse(update_response.json()['preferences']['notification_sound'])
        self.assertEqual(update_response.json()['preferences']['notification_sound_name'], 'bell')
        self.assertEqual(update_response.json()['preferences']['notification_volume'], 35)
        self.assertTrue(update_response.json()['preferences']['mentions'])

        rejected_response = self.client.patch(
            reverse('notification-preference-detail', args=[self.workspace.id]),
            data=json.dumps({'mentions': 'yes'}),
            content_type='application/json',
        )
        self.assertEqual(rejected_response.status_code, 400)

        invalid_sound = self.client.patch(
            reverse('notification-preference-detail', args=[self.workspace.id]),
            data=json.dumps({'notification_sound_name': 'airhorn'}),
            content_type='application/json',
        )
        self.assertEqual(invalid_sound.status_code, 400)

        invalid_volume = self.client.patch(
            reverse('notification-preference-detail', args=[self.workspace.id]),
            data=json.dumps({'notification_volume': 101}),
            content_type='application/json',
        )
        self.assertEqual(invalid_volume.status_code, 400)

    def test_disabled_task_update_preference_suppresses_notification(self):
        teammate = User.objects.create_user(username='notif-pref@example.com', email='notif-pref@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        NotificationPreference.objects.create(workspace=self.workspace, user=teammate, task_updates=False)

        create_response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Ship the release notes', 'assignee_id': teammate.id}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(create_response.status_code, 201)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=teammate, kind='task_assigned').count(), 0)

        other_teammate = User.objects.create_user(username='notif-pref-2@example.com', email='notif-pref-2@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=other_teammate, role='member')
        second_response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Draft the changelog', 'assignee_id': other_teammate.id}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(second_response.status_code, 201)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=other_teammate, kind='task_assigned').count(), 1)

    def test_chat_replies_and_mentions_are_supported(self):
        teammate = User.objects.create_user(username='member@example.com', email='member@example.com', first_name='Team', last_name='Member', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        message_response = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'general', 'message': '@member please review this.'}),
            content_type='application/json',
        )
        self.assertEqual(message_response.status_code, 201)
        message_id = message_response.json()['message']['id']
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=teammate, kind='mention').count(), 1)
        reply_response = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'general', 'message': 'I will review it.', 'parent_id': message_id}),
            content_type='application/json',
        )
        self.assertEqual(reply_response.status_code, 201)
        self.assertEqual(reply_response.json()['message']['parent_id'], message_id)
        self.assertEqual(self.client.get(reverse('chat-message-list', args=[self.workspace.id])).json()['messages'][0]['reply_count'], 1)

    def test_channels_are_created_separately_and_private_channels_are_scoped(self):
        teammate = User.objects.create_user(username='private-member@example.com', email='private-member@example.com', password='secure-pass-123')
        outsider = User.objects.create_user(username='private-outsider@example.com', email='private-outsider@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        Membership.objects.create(workspace=self.workspace, user=outsider, role='member')
        response = self.client.post(
            reverse('chat-channel-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Product Launch', 'description': 'Private launch planning', 'is_private': True, 'member_ids': [teammate.id]}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['channel']['name'], 'product-launch')
        self.assertTrue(ChatChannel.objects.get(name='product-launch').members.filter(id=teammate.id).exists())

        self.client.force_login(outsider)
        listed_names = [channel['name'] for channel in self.client.get(reverse('chat-channel-list', args=[self.workspace.id])).json()['channels']]
        self.assertNotIn('product-launch', listed_names)
        denied = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'product-launch', 'message': 'I should not see this.'}),
            content_type='application/json',
        )
        self.assertEqual(denied.status_code, 403)

    def test_direct_conversation_is_reused_and_messages_are_private(self):
        teammate = User.objects.create_user(username='dm-member@example.com', email='dm-member@example.com', password='secure-pass-123')
        outsider = User.objects.create_user(username='dm-outsider@example.com', email='dm-outsider@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        Membership.objects.create(workspace=self.workspace, user=outsider, role='member')
        first = self.client.post(reverse('direct-conversation-list', args=[self.workspace.id]), data=json.dumps({'participant_ids': [teammate.id]}), content_type='application/json')
        second = self.client.post(reverse('direct-conversation-list', args=[self.workspace.id]), data=json.dumps({'recipient_id': teammate.id}), content_type='application/json')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()['conversation']['id'], second.json()['conversation']['id'])
        conversation_id = first.json()['conversation']['id']
        sent = self.client.post(reverse('direct-message-list', args=[conversation_id]), data=json.dumps({'message': 'Private hello'}), content_type='application/json')
        self.assertEqual(sent.status_code, 201)
        self.assertEqual(DirectMessage.objects.get().author, self.user)

        self.client.force_login(outsider)
        self.assertEqual(self.client.get(reverse('direct-message-list', args=[conversation_id])).status_code, 404)

    def test_follow_up_can_be_assigned_and_notifies_teammate(self):
        teammate = User.objects.create_user(username='follow-up-member@example.com', email='follow-up-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        task = Task.objects.create(workspace=self.workspace, title='Prepare launch handoff')
        response = self.client.post(
            reverse('follow-up-list', args=[self.workspace.id]),
            data=json.dumps({'note': 'Confirm launch approval', 'assigned_to': teammate.id, 'due_date': '2026-09-04', 'task_id': task.id}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['follow_up']['assigned_to'], teammate.id)
        self.assertEqual(response.json()['follow_up']['task_id'], task.id)
        self.assertEqual(response.json()['follow_up']['assigned_to_name'], 'follow-up-member@example.com')
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=teammate, kind='follow_up_assigned').count(), 1)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_created').count(), 1)

        follow_up_id = response.json()['follow_up']['id']
        update_response = self.client.patch(
            reverse('follow-up-detail', args=[follow_up_id]),
            data=json.dumps({'assigned_to': None}),
            content_type='application/json',
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertIsNone(update_response.json()['follow_up']['assigned_to'])
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_assigned').count(), 1)

    def test_follow_up_reassignment_records_activity_history(self):
        first_teammate = User.objects.create_user(username='reassign-first@example.com', email='reassign-first@example.com', password='secure-pass-123')
        second_teammate = User.objects.create_user(username='reassign-second@example.com', email='reassign-second@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=first_teammate, role='member')
        Membership.objects.create(workspace=self.workspace, user=second_teammate, role='member')
        follow_up_id = self.client.post(
            reverse('follow-up-list', args=[self.workspace.id]),
            data=json.dumps({'note': 'Confirm rollout', 'assigned_to': first_teammate.id}),
            content_type='application/json',
        ).json()['follow_up']['id']

        reassign_response = self.client.patch(
            reverse('follow-up-detail', args=[follow_up_id]),
            data=json.dumps({'assigned_to': second_teammate.id}),
            content_type='application/json',
        )
        self.assertEqual(reassign_response.status_code, 200)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_assigned').count(), 1)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=second_teammate, kind='follow_up_assigned').count(), 1)

        unassign_response = self.client.patch(
            reverse('follow-up-detail', args=[follow_up_id]),
            data=json.dumps({'assigned_to': None}),
            content_type='application/json',
        )
        self.assertEqual(unassign_response.status_code, 200)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_assigned').count(), 2)
        self.assertEqual(WorkspaceNotification.objects.filter(kind='follow_up_assigned').count(), 2)

    def test_follow_up_due_date_change_records_activity(self):
        follow_up_id = self.client.post(
            reverse('follow-up-list', args=[self.workspace.id]),
            data=json.dumps({'note': 'Confirm budget sign-off'}),
            content_type='application/json',
        ).json()['follow_up']['id']

        set_response = self.client.patch(
            reverse('follow-up-detail', args=[follow_up_id]),
            data=json.dumps({'due_date': '2026-09-10'}),
            content_type='application/json',
        )
        self.assertEqual(set_response.status_code, 200)
        self.assertEqual(set_response.json()['follow_up']['due_date'], '2026-09-10')
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_due_date').count(), 1)

        clear_response = self.client.patch(
            reverse('follow-up-detail', args=[follow_up_id]),
            data=json.dumps({'due_date': None}),
            content_type='application/json',
        )
        self.assertEqual(clear_response.status_code, 200)
        self.assertIsNone(clear_response.json()['follow_up']['due_date'])
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_due_date').count(), 2)

    def test_follow_up_completion_notifies_creator_and_records_activity(self):
        teammate = User.objects.create_user(username='completion-member@example.com', email='completion-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        response = self.client.post(
            reverse('follow-up-list', args=[self.workspace.id]),
            data=json.dumps({'note': 'Confirm handoff', 'assigned_to': teammate.id}),
            content_type='application/json',
        )
        self.client.force_login(teammate)
        update_response = self.client.patch(
            reverse('follow-up-detail', args=[response.json()['follow_up']['id']]),
            data=json.dumps({'status': 'completed'}),
            content_type='application/json',
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.user, kind='follow_up_completed').count(), 1)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_status').count(), 1)
        reopen_response = self.client.patch(
            reverse('follow-up-detail', args=[response.json()['follow_up']['id']]),
            data=json.dumps({'status': 'open'}),
            content_type='application/json',
        )
        self.assertEqual(reopen_response.status_code, 200)
        self.assertEqual(reopen_response.json()['follow_up']['status'], 'open')
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_status').count(), 2)

    def test_follow_up_permissions_limit_member_edits(self):
        creator_follow_up = self.client.post(
            reverse('follow-up-list', args=[self.workspace.id]),
            data=json.dumps({'note': 'Review the contract'}),
            content_type='application/json',
        ).json()['follow_up']
        teammate = User.objects.create_user(username='follow-up-outsider@example.com', email='follow-up-outsider@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(teammate)

        forbidden_response = self.client.patch(
            reverse('follow-up-detail', args=[creator_follow_up['id']]),
            data=json.dumps({'status': 'completed'}),
            content_type='application/json',
        )
        self.assertEqual(forbidden_response.status_code, 403)

        self.client.force_login(self.user)
        assigned_response = self.client.post(
            reverse('follow-up-list', args=[self.workspace.id]),
            data=json.dumps({'note': 'Confirm the handoff', 'assigned_to': teammate.id}),
            content_type='application/json',
        ).json()['follow_up']
        self.client.force_login(teammate)
        allowed_response = self.client.patch(
            reverse('follow-up-detail', args=[assigned_response['id']]),
            data=json.dumps({'status': 'completed'}),
            content_type='application/json',
        )
        self.assertEqual(allowed_response.status_code, 200)
        reassignment_response = self.client.patch(
            reverse('follow-up-detail', args=[assigned_response['id']]),
            data=json.dumps({'assigned_to': None}),
            content_type='application/json',
        )
        self.assertEqual(reassignment_response.status_code, 403)

        delete_response = self.client.delete(reverse('follow-up-detail', args=[creator_follow_up['id']]))
        self.assertEqual(delete_response.status_code, 403)
        self.client.force_login(self.user)
        owner_delete_response = self.client.delete(reverse('follow-up-detail', args=[creator_follow_up['id']]))
        self.assertEqual(owner_delete_response.status_code, 200)
        self.assertTrue(ActivityEvent.objects.filter(workspace=self.workspace, kind='follow_up_deleted').exists())

    def test_task_attachment_upload_is_scoped_and_validated(self):
        task = Task.objects.create(workspace=self.workspace, title='Attach brief')
        upload = SimpleUploadedFile('brief.txt', b'project notes', content_type='text/plain')
        response = self.client.post(reverse('task-attachment-list', args=[task.id]), data={'file': upload})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['attachment']['original_name'], 'brief.txt')
        attachment = TaskAttachment.objects.get()
        self.assertEqual(self.client.get(reverse('task-attachment-list', args=[task.id])).json()['attachments'][0]['id'], attachment.id)
        delete_response = self.client.delete(reverse('task-attachment-detail', args=[attachment.id]))
        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(TaskAttachment.objects.exists())
        self.assertTrue(ActivityEvent.objects.filter(workspace=self.workspace, kind='task_attachment_deleted').exists())

    def test_archiving_task_retains_attachment_and_permanent_delete_removes_it(self):
        task = Task.objects.create(workspace=self.workspace, title='Delete attachment with task')
        attachment = TaskAttachment.objects.create(
            task=task,
            uploaded_by=self.user,
            file=SimpleUploadedFile('cleanup.txt', b'private notes', content_type='text/plain'),
            original_name='cleanup.txt',
        )
        file_path = Path(attachment.file.path)
        response = self.client.delete(reverse('task-detail', args=[task.id]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(file_path.exists())
        self.assertTrue(TaskAttachment.objects.filter(id=attachment.id).exists())
        response = self.client.delete(f"{reverse('task-detail', args=[task.id])}?permanent=true")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(file_path.exists())
        self.assertFalse(TaskAttachment.objects.filter(id=attachment.id).exists())

    def test_members_cannot_delete_attachments_on_unassigned_tasks(self):
        task = Task.objects.create(workspace=self.workspace, title='Owner task', assignee=self.user)
        upload = SimpleUploadedFile('owner-notes.txt', b'private notes', content_type='text/plain')
        attachment = TaskAttachment.objects.create(task=task, uploaded_by=self.user, file=upload, original_name='owner-notes.txt')
        teammate = User.objects.create_user(username='attachment-member@example.com', email='attachment-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(teammate)
        download_response = self.client.get(reverse('task-attachment-download', args=[attachment.id]))
        self.assertEqual(download_response.status_code, 200)
        upload_response = self.client.post(
            reverse('task-attachment-list', args=[Task.objects.create(workspace=self.workspace, title='Unassigned task').id]),
            data={'file': SimpleUploadedFile('member-notes.txt', b'private notes', content_type='text/plain')},
        )
        self.assertEqual(upload_response.status_code, 403)
        outsider = User.objects.create_user(username='outside@example.com', email='outside@example.com', password='secure-pass-123')
        self.client.force_login(outsider)
        outside_download = self.client.get(reverse('task-attachment-download', args=[attachment.id]))
        self.assertEqual(outside_download.status_code, 404)
        self.client.force_login(teammate)
        response = self.client.delete(reverse('task-attachment-detail', args=[attachment.id]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(TaskAttachment.objects.filter(id=attachment.id).exists())
        missing = TaskAttachment.objects.create(task=task, uploaded_by=self.user, file='task-attachments/missing.txt', original_name='missing.txt')
        self.client.force_login(self.user)
        missing_response = self.client.get(reverse('task-attachment-download', args=[missing.id]))
        self.assertEqual(missing_response.status_code, 404)
        missing.delete()

    def test_calendar_reminders_and_ics_export(self):
        create_response = self.client.post(
            reverse('calendar-event-list', args=[self.workspace.id]),
            data=json.dumps({'title': 'Planning', 'start_at': '2026-09-02T10:00:00Z', 'end_at': '2026-09-02T10:30:00Z', 'reminder_minutes': 30}),
            content_type='application/json',
        )
        self.assertEqual(create_response.status_code, 201)
        event_id = create_response.json()['event']['id']
        self.assertEqual(create_response.json()['event']['reminder_minutes'], 30)
        invalid_response = self.client.patch(reverse('calendar-event-detail', args=[self.workspace.id, event_id]), data=json.dumps({'reminder_minutes': -1}), content_type='application/json')
        self.assertEqual(invalid_response.status_code, 400)
        ics_response = self.client.get(reverse('calendar-ics', args=[self.workspace.id]))
        self.assertEqual(ics_response.status_code, 200)
        self.assertEqual(ics_response['Content-Type'], 'text/calendar; charset=utf-8')
        ics_body = ics_response.content.decode()
        self.assertIn('CALSCALE:GREGORIAN', ics_body)
        self.assertIn('METHOD:PUBLISH', ics_body)
        self.assertIn('SUMMARY:Planning', ics_body)

    def test_calendar_reminder_is_delivered_once_when_due(self):
        start_at = timezone.now() + timedelta(minutes=10)
        event = CalendarEvent.objects.create(
            workspace=self.workspace,
            title='Reminder review',
            start_at=start_at,
            end_at=start_at + timedelta(minutes=30),
            reminder_minutes=15,
            created_by=self.user,
        )
        first_response = self.client.get(reverse('calendar-event-list', args=[self.workspace.id]))
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(WorkspaceNotification.objects.filter(kind='calendar_reminder', recipient=self.user).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.user.email])
        event.refresh_from_db()
        self.assertIsNotNone(event.reminder_sent_at)
        self.client.get(reverse('calendar-event-list', args=[self.workspace.id]))
        self.assertEqual(WorkspaceNotification.objects.filter(kind='calendar_reminder', recipient=self.user).count(), 1)

    def test_reminder_command_delivers_due_workspace_reminders(self):
        start_at = timezone.now() + timedelta(minutes=10)
        CalendarEvent.objects.create(
            workspace=self.workspace,
            title='Worker reminder',
            start_at=start_at,
            end_at=start_at + timedelta(minutes=30),
            reminder_minutes=15,
            created_by=self.user,
        )
        output = StringIO()
        call_command('deliver_calendar_reminders', stdout=output)
        self.assertEqual(WorkspaceNotification.objects.filter(kind='calendar_reminder', recipient=self.user).count(), 1)
        self.assertIn('Delivered 1 calendar reminder(s).', output.getvalue())

    def test_report_summary_returns_workspace_metrics(self):
        Task.objects.create(workspace=self.workspace, title='Blocked work', status='blocked', assignee=self.user)
        Task.objects.create(workspace=self.workspace, title='Finished work', status='done', assignee=self.user)
        response = self.client.get(reverse('report-summary', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        summary = response.json()['summary']
        self.assertEqual(summary['total_tasks'], 2)
        self.assertEqual(summary['blocked_tasks'], 1)
        self.assertEqual(summary['status_counts']['done'], 1)
        self.assertEqual(summary['workload'][0]['open'], 1)

    def test_member_task_permissions_are_scoped_by_assignment(self):
        teammate = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        task = Task.objects.create(workspace=self.workspace, title='Owner task', assignee=self.user)
        assigned_task = Task.objects.create(workspace=self.workspace, title='Member task', assignee=teammate)
        self.client.force_login(teammate)
        update_response = self.client.patch(reverse('task-detail', args=[task.id]), data=json.dumps({'status': 'done'}), content_type='application/json')
        self.assertEqual(update_response.status_code, 403)
        reassign_response = self.client.patch(reverse('task-detail', args=[assigned_task.id]), data=json.dumps({'assignee_id': self.user.id}), content_type='application/json')
        self.assertEqual(reassign_response.status_code, 403)
        member_update = self.client.patch(reverse('task-detail', args=[assigned_task.id]), data=json.dumps({'title': 'Member task updated', 'status': 'in_progress'}), content_type='application/json')
        self.assertEqual(member_update.status_code, 200)
        self.assertEqual(member_update.json()['task']['title'], 'Member task updated')
        delete_response = self.client.delete(reverse('task-detail', args=[task.id]))
        self.assertEqual(delete_response.status_code, 403)

    def test_audit_logs_are_visible_to_workspace_leaders_only(self):
        self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Audited task'}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        response = self.client.get(reverse('audit-log-list', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(len(response.json()['audit_logs']), 1)
        teammate = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(teammate)
        denied = self.client.get(reverse('audit-log-list', args=[self.workspace.id]))
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(AuditLog.objects.filter(workspace=self.workspace).exists())

    def test_owner_can_cancel_pending_invitation(self):
        invitation = WorkspaceInvitation.objects.create(
            workspace=self.workspace,
            email='cancel@example.com',
            invited_by=self.user,
            role='member',
        )
        response = self.client.delete(reverse('invitation-detail', args=[self.workspace.id, invitation.id]))
        self.assertEqual(response.status_code, 200)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'cancelled')
        self.assertTrue(ActivityEvent.objects.filter(workspace=self.workspace, kind='invitation_cancelled').exists())

    def test_user_cannot_read_another_workspace_tasks(self):
        other_user = User.objects.create_user(username='other@example.com', email='other@example.com', password='secure-pass-123')
        other_workspace = Workspace.objects.create(name='Other', slug='other')
        Membership.objects.create(workspace=other_workspace, user=other_user, role='owner')
        Task.objects.create(title='Private task', workspace=other_workspace)

        response = self.client.get(reverse('task-list'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['tasks'], [])

    def test_task_list_is_scoped_to_the_requested_workspace(self):
        other_workspace = Workspace.objects.create(name='Sister', slug='sister')
        Membership.objects.create(workspace=other_workspace, user=self.user, role='owner')
        Task.objects.create(workspace=self.workspace, title='Northstar task')
        Task.objects.create(workspace=other_workspace, title='Sister task')

        scoped_response = self.client.get(reverse('task-list'), HTTP_X_WORKSPACE_ID=str(self.workspace.id))
        self.assertEqual(scoped_response.status_code, 200)
        self.assertEqual([task['title'] for task in scoped_response.json()['tasks']], ['Northstar task'])

        other_response = self.client.get(reverse('task-list'), HTTP_X_WORKSPACE_ID=str(other_workspace.id))
        self.assertEqual(other_response.status_code, 200)
        self.assertEqual([task['title'] for task in other_response.json()['tasks']], ['Sister task'])

    def test_task_list_rejects_a_workspace_the_user_does_not_belong_to(self):
        other_workspace = Workspace.objects.create(name='Foreign', slug='foreign')
        response = self.client.get(reverse('task-list'), HTTP_X_WORKSPACE_ID=str(other_workspace.id))
        self.assertEqual(response.status_code, 403)

    def test_calendar_event_requires_valid_time_range(self):
        response = self.client.post(
            reverse('calendar-event-list', args=[self.workspace.id]),
            data=json.dumps({'title': 'Daily sync', 'start_at': '2026-09-02T10:00:00Z', 'end_at': '2026-09-02T09:00:00Z'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(CalendarEvent.objects.count(), 0)

    def test_calendar_event_is_scoped_to_workspace(self):
        response = self.client.post(
            reverse('calendar-event-list', args=[self.workspace.id]),
            data=json.dumps({'title': 'Daily sync', 'start_at': '2026-09-02T10:00:00Z', 'end_at': '2026-09-02T10:30:00Z'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        list_response = self.client.get(reverse('calendar-event-list', args=[self.workspace.id]))
        self.assertEqual(len(list_response.json()['events']), 1)

    def test_daily_check_in_is_idempotent_for_a_member(self):
        url = reverse('check-in-list', args=[self.workspace.id])
        payload = {'date': '2026-09-02', 'completed': 'Reviewed launch brief', 'next_steps': 'Share with team'}
        first = self.client.post(url, data=json.dumps(payload), content_type='application/json')
        second = self.client.post(url, data=json.dumps({**payload, 'blockers': 'Waiting on approval'}), content_type='application/json')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(CheckIn.objects.count(), 1)
        self.assertEqual(second.json()['check_in']['blockers'], 'Waiting on approval')

    def test_check_in_records_activity_and_notifies_the_team_and_leaders_of_blockers(self):
        teammate = User.objects.create_user(username='checkin-member@example.com', email='checkin-member@example.com', password='secure-pass-123')
        manager = User.objects.create_user(username='checkin-manager@example.com', email='checkin-manager@example.com', password='secure-pass-123')
        team_member = User.objects.create_user(username='checkin-team@example.com', email='checkin-team@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=team_member, role='member')
        self.client.force_login(teammate)
        response = self.client.post(
            reverse('check-in-list', args=[self.workspace.id]),
            data=json.dumps({'date': '2026-09-02', 'completed': 'Reviewed the brief.', 'blockers': 'Waiting on approval.'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(ActivityEvent.objects.filter(workspace=self.workspace, kind='check_in_submitted').count(), 1)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.user, kind='check_in_blocker').count(), 1)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=manager, kind='check_in_blocker').count(), 1)
        team_recipients = set(
            WorkspaceNotification.objects
            .filter(workspace=self.workspace, kind='check_in_submitted')
            .exclude(recipient=teammate)
            .values_list('recipient_id', flat=True)
        )
        self.assertEqual(team_recipients, {self.user.id, manager.id, team_member.id})
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=teammate, kind='check_in_submitted').count(), 1)

    def test_check_in_update_notifies_the_team_without_repeating_unchanged_blocker_alerts(self):
        teammate = User.objects.create_user(username='checkin-member@example.com', email='checkin-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(teammate)
        url = reverse('check-in-list', args=[self.workspace.id])
        payload = {'date': '2026-09-02', 'completed': 'First update', 'blockers': 'Waiting on approval.'}
        self.client.post(url, data=json.dumps(payload), content_type='application/json')
        self.client.post(url, data=json.dumps({**payload, 'completed': 'Second update'}), content_type='application/json')
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.user, kind='check_in_submitted').count(), 2)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.user, kind='check_in_blocker').count(), 1)

    def test_check_in_blocker_change_alerts_and_clear_alert(self):
        teammate = User.objects.create_user(username='checkin-member@example.com', email='checkin-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(teammate)
        url = reverse('check-in-list', args=[self.workspace.id])
        self.client.post(url, data=json.dumps({'date': '2026-09-02', 'completed': 'Update', 'blockers': 'First blocker'}), content_type='application/json')
        self.client.post(url, data=json.dumps({'date': '2026-09-02', 'completed': 'Update', 'blockers': 'Second blocker'}), content_type='application/json')
        self.client.post(url, data=json.dumps({'date': '2026-09-02', 'completed': 'Update', 'blockers': ''}), content_type='application/json')
        notifications = WorkspaceNotification.objects.filter(recipient=self.user, kind='check_in_blocker').order_by('created_at')
        self.assertEqual(notifications.count(), 3)
        self.assertEqual(notifications.last().title, 'checkin-member@example.com cleared a blocker')

    def test_check_in_team_notifications_exclude_submitter_and_keep_receipt(self):
        # The team broadcast must not loop back to the person who submitted,
        # but the submitter does get their own receipt so the bell is not empty
        # when they are the only member in the workspace.
        self.client.force_login(self.user)
        self.client.post(
            reverse('check-in-list', args=[self.workspace.id]),
            data=json.dumps({'date': '2026-09-02', 'completed': 'Owner update'}),
            content_type='application/json',
        )
        self.assertFalse(
            WorkspaceNotification.objects
            .filter(recipient=self.user, kind='check_in_submitted', title__contains='Owner update')
            .exists()
        )
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.user, kind='check_in_submitted').count(), 1)

    def test_a_solo_owner_sees_their_own_check_in_in_the_notification_feed(self):
        # Reported bug: in a workspace whose only member is the owner, a
        # check-in produced no notification at all, so neither the bell nor the
        # notifications page ever showed one.
        self.client.force_login(self.user)
        self.client.post(
            reverse('check-in-list', args=[self.workspace.id]),
            data=json.dumps({'date': '2026-09-02', 'completed': 'Solo update'}),
            content_type='application/json',
        )
        feed = self.client.get(reverse('notification-list', args=[self.workspace.id])).json()['notifications']
        self.assertEqual([row['kind'] for row in feed], ['check_in_submitted'])
        self.assertEqual(feed[0]['target_type'], 'check_in')

    def test_check_in_settings_are_restricted_and_validated(self):
        url = reverse('workspace-check-in-settings', args=[self.workspace.id])
        member = User.objects.create_user(username='settings-member@example.com', email='settings-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')
        self.client.force_login(member)
        self.assertFalse(self.client.get(url).json()['can_manage'])
        self.assertEqual(self.client.patch(url, data=json.dumps({'check_in_reminder_hour': 10}), content_type='application/json').status_code, 403)
        self.client.force_login(self.user)
        self.assertEqual(self.client.patch(url, data=json.dumps({'check_in_reminder_hour': 24}), content_type='application/json').status_code, 400)
        saved = self.client.patch(url, data=json.dumps({'check_in_reminder_hour': 10}), content_type='application/json')
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()['settings']['check_in_reminder_hour'], 10)

    def test_check_in_automation_reminds_missing_members_and_deduplicates(self):
        teammate = User.objects.create_user(username='automation-member@example.com', email='automation-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        setting = WorkspaceSetting.objects.create(workspace=self.workspace, check_in_reminder_hour=timezone.localtime(timezone.now()).hour)
        counts = run_workspace_automation(self.workspace.id)
        self.assertEqual(counts['check_in_reminders'], 2)
        self.assertEqual(counts['check_in_summary'], 1)
        self.assertEqual(run_workspace_automation(self.workspace.id)['check_in_reminders'], 0)
        self.assertEqual(WorkspaceNotification.objects.filter(kind='check_in_reminder').count(), 2)
        self.assertEqual(WorkspaceNotification.objects.filter(kind='check_in_summary').count(), 1)
        setting.delete()

    def test_mentions_match_exact_normalized_email_name_and_do_not_duplicate_comment_alerts(self):
        teammate = User.objects.create_user(username='jane.doe@example.com', email='jane.doe@example.com', password='secure-pass-123', first_name='Jane')
        other = User.objects.create_user(username='john@example.com', email='john@example.com', password='secure-pass-123', first_name='John')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        Membership.objects.create(workspace=self.workspace, user=other, role='member')
        task = Task.objects.create(workspace=self.workspace, title='Mention task', assignee=self.user)
        self.client.post(reverse('task-comment-list', args=[task.id]), data=json.dumps({'body': 'Thanks @jane.doe.'}), content_type='application/json')
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=teammate, kind='mention').count(), 1)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.user, kind='task_comment').count(), 0)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=other, kind='mention').count(), 0)
        self.client.post(reverse('task-comment-list', args=[task.id]), data=json.dumps({'body': 'Thanks @johnny.'}), content_type='application/json')
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=other, kind='mention').count(), 0)

    def test_mentions_work_in_check_in_follow_up_and_document_comments(self):
        teammate = User.objects.create_user(username='comment-target@example.com', email='comment-target@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        self.client.force_login(self.user)
        check_in = CheckIn.objects.create(workspace=self.workspace, user=teammate, date='2026-09-02')
        follow_up = FollowUp.objects.create(workspace=self.workspace, created_by=self.user, note='Follow up')
        document = WorkspaceDocument.objects.create(workspace=self.workspace, created_by=self.user, title='Doc', content={})
        responses = [
            self.client.post(reverse('check-in-comment-list', args=[self.workspace.id, check_in.id]), data=json.dumps({'body': 'Please see @comment-target.'}), content_type='application/json'),
            self.client.post(reverse('follow-up-comment-list', args=[follow_up.id]), data=json.dumps({'body': 'Please see @comment-target.'}), content_type='application/json'),
            self.client.post(reverse('workspace-document-comment-list', args=[self.workspace.id, document.id]), data=json.dumps({'body': 'Please see @comment-target.'}), content_type='application/json'),
        ]
        self.assertEqual([response.status_code for response in responses], [201, 201, 201])
        self.assertEqual(
            set(WorkspaceNotification.objects.filter(recipient=teammate, kind='mention').values_list('target_type', flat=True)),
            {'check_in', 'follow_up', 'document'},
        )

    def test_check_in_rejects_oversized_text(self):
        response = self.client.post(
            reverse('check-in-list', args=[self.workspace.id]),
            data=json.dumps({'date': '2026-09-02', 'completed': 'x' * 4001}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn('4000 characters', response.json()['error'])
        self.assertEqual(CheckIn.objects.count(), 0)

    def test_chat_message_is_created_for_the_current_member(self):
        response = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'general', 'message': 'Launch sync is ready.'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(ChatMessage.objects.get().author, self.user)

    def test_follow_up_cannot_reference_another_workspace_task(self):
        other_workspace = Workspace.objects.create(name='Other', slug='other-follow-up')
        other_task = Task.objects.create(workspace=other_workspace, title='Private task')
        response = self.client.post(
            reverse('follow-up-list', args=[self.workspace.id]),
            data=json.dumps({'note': 'Request review', 'task_id': other_task.id}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(FollowUp.objects.count(), 0)

    def test_inviting_an_existing_user_puts_the_invitation_in_their_bell(self):
        invitee = User.objects.create_user(username='invitee', email='invitee@example.com', password='x')
        home = Workspace.objects.create(name='Invitee Home', slug='invitee-home')
        Membership.objects.create(workspace=home, user=invitee, role='member')
        url = reverse('invitation-list', args=[self.workspace.id])
        self.client.post(url, data=json.dumps({'email': 'invitee@example.com', 'role': 'member'}), content_type='application/json')
        invitation = WorkspaceInvitation.objects.get()
        alert = WorkspaceNotification.objects.get(recipient=invitee, kind='workspace_invitation')
        self.assertEqual(alert.workspace_id, home.id)
        self.assertEqual(alert.target_type, 'workspace_invitation')
        self.assertEqual(alert.target_id, str(invitation.id))
        # A brand-new address has no account to notify.
        self.client.post(url, data=json.dumps({'email': 'nobody@example.com', 'role': 'member'}), content_type='application/json')
        self.assertEqual(WorkspaceNotification.objects.filter(kind='workspace_invitation').count(), 1)

    def test_placeholder_named_workspace_cannot_invite_until_renamed(self):
        self.workspace.name = 'My Workspace'
        self.workspace.save()
        url = reverse('invitation-list', args=[self.workspace.id])
        blocked = self.client.post(url, data=json.dumps({'email': 'a@example.com', 'role': 'member'}), content_type='application/json')
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()['code'], 'workspace_rename_required')
        self.assertEqual(WorkspaceInvitation.objects.count(), 0)
        renamed = self.client.post(reverse('workspace-rename', args=[self.workspace.id]), data=json.dumps({'name': '  Acme   Studio '}), content_type='application/json')
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json()['workspace']['name'], 'Acme Studio')
        allowed = self.client.post(url, data=json.dumps({'email': 'a@example.com', 'role': 'member'}), content_type='application/json')
        self.assertEqual(allowed.status_code, 201)

    def test_manager_can_rename_but_member_cannot(self):
        manager = User.objects.create_user(username='mgr', email='mgr@example.com', password='x')
        member = User.objects.create_user(username='mem', email='mem@example.com', password='x')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')
        url = reverse('workspace-rename', args=[self.workspace.id])
        body = json.dumps({'name': 'Renamed'})
        self.client.force_login(member)
        self.assertEqual(self.client.post(url, data=body, content_type='application/json').status_code, 403)
        self.client.force_login(manager)
        self.assertEqual(self.client.post(url, data=body, content_type='application/json').status_code, 200)
        self.workspace.refresh_from_db()
        self.assertEqual(self.workspace.name, 'Renamed')

    def test_owner_can_create_a_workspace_invitation(self):
        response = self.client.post(
            reverse('invitation-list', args=[self.workspace.id]),
            data=json.dumps({'email': 'new-member@example.com', 'role': 'member'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        invitation = WorkspaceInvitation.objects.get()
        self.assertEqual(invitation.email, 'new-member@example.com')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['new-member@example.com'])
        self.assertIn(invitation.token, mail.outbox[0].body)

        public_lookup = self.client.get(reverse('invitation-public-detail', args=[invitation.token]))
        self.assertEqual(public_lookup.status_code, 200)
        self.assertEqual(public_lookup.json()['invitation']['email'], 'new-member@example.com')
        self.assertEqual(public_lookup.json()['invitation']['workspace_name'], self.workspace.name)

        wrong_token = self.client.get(reverse('invitation-public-detail', args=['not-a-real-token']))
        self.assertEqual(wrong_token.status_code, 404)

    def test_invitation_creation_is_generic_for_existing_and_new_accounts(self):
        User.objects.create_user(username='existing-elsewhere@example.com', email='existing-elsewhere@example.com', password='secure-pass-123')
        for email in ('existing-elsewhere@example.com', 'brand-new-person@example.com'):
            response = self.client.post(
                reverse('invitation-list', args=[self.workspace.id]),
                data=json.dumps({'email': email, 'role': 'member'}),
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 201)
            body = response.json()
            self.assertEqual(set(body['invitation']), {'id', 'workspace_id', 'email', 'role', 'status', 'invited_by', 'invited_by_name', 'created_at', 'last_sent_at', 'expires_at', 'token'})
            self.assertNotIn('name', body['invitation'])
            self.assertNotIn('avatar_url', body['invitation'])
            self.assertEqual(body['message'], f'Invitation sent to {email}. They will gain access after accepting.')

    def test_manager_cannot_invite_another_manager(self):
        manager = User.objects.create_user(username='manager@example.com', email='manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        self.client.force_login(manager)
        response = self.client.post(
            reverse('invitation-list', args=[self.workspace.id]),
            data=json.dumps({'email': 'new-manager@example.com', 'role': 'manager'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)
        member_role_response = self.client.post(
            reverse('invitation-list', args=[self.workspace.id]),
            data=json.dumps({'email': 'new-member2@example.com', 'role': 'member'}),
            content_type='application/json',
        )
        self.assertEqual(member_role_response.status_code, 201)

    def test_cannot_invite_own_email(self):
        response = self.client.post(
            reverse('invitation-list', args=[self.workspace.id]),
            data=json.dumps({'email': self.user.email, 'role': 'member'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_duplicate_pending_invitation_is_rejected_not_recreated(self):
        first = self.client.post(
            reverse('invitation-list', args=[self.workspace.id]),
            data=json.dumps({'email': 'dupe@example.com', 'role': 'member'}),
            content_type='application/json',
        )
        self.assertEqual(first.status_code, 201)
        second = self.client.post(
            reverse('invitation-list', args=[self.workspace.id]),
            data=json.dumps({'email': 'dupe@example.com', 'role': 'manager'}),
            content_type='application/json',
        )
        self.assertEqual(second.status_code, 409)
        self.assertEqual(WorkspaceInvitation.objects.filter(email='dupe@example.com').count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_resend_enforces_cooldown_and_rotates_token(self):
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='resend@example.com', role='member', invited_by=self.user)
        old_token = invitation.token
        immediate = self.client.post(reverse('invitation-resend', args=[self.workspace.id, invitation.id]))
        self.assertEqual(immediate.status_code, 429)
        invitation.last_sent_at = timezone.now() - timedelta(minutes=10)
        invitation.save(update_fields=['last_sent_at'])
        resent = self.client.post(reverse('invitation-resend', args=[self.workspace.id, invitation.id]))
        self.assertEqual(resent.status_code, 200)
        invitation.refresh_from_db()
        self.assertNotEqual(invitation.token, old_token)
        self.assertEqual(len(mail.outbox), 1)

    def test_expired_invitation_cannot_be_accepted(self):
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='expired@example.com', role='member', invited_by=self.user)
        invitation.last_sent_at = timezone.now() - timedelta(days=WorkspaceInvitation.EXPIRY_DAYS, minutes=1)
        invitation.save(update_fields=['last_sent_at'])
        invitee = User.objects.create_user(username='expired@example.com', email='expired@example.com', password='secure-pass-123')
        self.client.force_login(invitee)
        response = self.client.post(reverse('invitation-accept', args=[invitation.id]))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Membership.objects.filter(workspace=self.workspace, user=invitee).exists())

    def test_invitee_can_decline_and_a_second_accept_is_rejected(self):
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='decliner@example.com', role='member', invited_by=self.user)
        invitee = User.objects.create_user(username='decliner@example.com', email='decliner@example.com', password='secure-pass-123')
        self.client.force_login(invitee)
        decline = self.client.post(reverse('invitation-decline', args=[invitation.id]))
        self.assertEqual(decline.status_code, 200)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'declined')
        self.assertFalse(Membership.objects.filter(workspace=self.workspace, user=invitee).exists())
        accept_after_decline = self.client.post(reverse('invitation-accept', args=[invitation.id]))
        self.assertEqual(accept_after_decline.status_code, 409)

    def test_repeated_accept_does_not_duplicate_membership_or_change_role(self):
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='repeat@example.com', role='manager', invited_by=self.user)
        invitee = User.objects.create_user(username='repeat@example.com', email='repeat@example.com', password='secure-pass-123')
        self.client.force_login(invitee)
        first = self.client.post(reverse('invitation-accept', args=[invitation.id]))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(Membership.objects.filter(workspace=self.workspace, user=invitee).count(), 1)
        second_invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='repeat@example.com', role='member', invited_by=self.user, status='pending')
        second = self.client.post(reverse('invitation-accept', args=[second_invitation.id]))
        self.assertEqual(second.status_code, 200)
        self.assertEqual(Membership.objects.filter(workspace=self.workspace, user=invitee).count(), 1)
        membership = Membership.objects.get(workspace=self.workspace, user=invitee)
        self.assertEqual(membership.role, 'manager')

    def test_revoked_invitation_cannot_be_accepted(self):
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='revoked@example.com', role='member', invited_by=self.user)
        self.client.delete(reverse('invitation-detail', args=[self.workspace.id, invitation.id]))
        invitee = User.objects.create_user(username='revoked@example.com', email='revoked@example.com', password='secure-pass-123')
        self.client.force_login(invitee)
        response = self.client.post(reverse('invitation-accept', args=[invitation.id]))
        self.assertEqual(response.status_code, 409)

    def test_regular_member_cannot_create_a_workspace_invitation(self):
        member = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')
        self.client.login(username='member@example.com', password='secure-pass-123')
        response = self.client.post(
            reverse('invitation-list', args=[self.workspace.id]),
            data=json.dumps({'email': 'new-member@example.com'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_regular_member_cannot_create_a_project(self):
        member = User.objects.create_user(username='project-member@example.com', email='project-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')
        self.client.login(username='project-member@example.com', password='secure-pass-123')
        response = self.client.post(
            reverse('project-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Restricted project'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_invited_user_can_accept_an_invitation(self):
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='invitee@example.com', role='member', invited_by=self.user)
        invitee = User.objects.create_user(username='invitee@example.com', email='invitee@example.com', password='secure-pass-123')
        self.client.login(username=invitee.username, password='secure-pass-123')
        response = self.client.post(reverse('invitation-accept', args=[invitation.id]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Membership.objects.filter(workspace=self.workspace, user=invitee).exists())
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'accepted')

    def test_invitation_cannot_be_accepted_by_a_different_email(self):
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='invitee@example.com', role='member', invited_by=self.user)
        other = User.objects.create_user(username='other-invitee@example.com', email='other-invitee@example.com', password='secure-pass-123')
        self.client.login(username=other.username, password='secure-pass-123')
        response = self.client.post(reverse('invitation-accept', args=[invitation.id]))
        self.assertEqual(response.status_code, 403)

    def test_owner_can_change_member_role_and_remove_member(self):
        member = User.objects.create_user(username='managed@example.com', email='managed@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')
        role_response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, member.id]),
            data=json.dumps({'role': 'manager'}),
            content_type='application/json',
        )
        self.assertEqual(role_response.status_code, 200)
        remove_response = self.client.delete(reverse('member-detail', args=[self.workspace.id, member.id]))
        self.assertEqual(remove_response.status_code, 200)
        self.assertFalse(Membership.objects.filter(workspace=self.workspace, user=member).exists())

    def test_manager_cannot_change_another_manager_or_owner(self):
        manager = User.objects.create_user(username='manager@example.com', email='manager@example.com', password='secure-pass-123')
        other_manager = User.objects.create_user(username='other-manager@example.com', email='other-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=other_manager, role='manager')
        self.client.login(username=manager.username, password='secure-pass-123')
        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, other_manager.id]),
            data=json.dumps({'role': 'member'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_owner_can_update_and_delete_a_project(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        update = self.client.patch(
            reverse('project-detail', args=[self.workspace.id, project.id]),
            data=json.dumps({'status': 'active', 'due_date': '2026-09-10'}),
            content_type='application/json',
        )
        self.assertEqual(update.status_code, 200)
        self.assertEqual(update.json()['project']['status'], 'active')
        delete = self.client.delete(reverse('project-detail', args=[self.workspace.id, project.id]))
        self.assertEqual(delete.status_code, 200)

    def test_project_budget_and_expenses(self):
        project = Project.objects.create(workspace=self.workspace, name='Rebrand')
        budget_update = self.client.patch(
            reverse('project-detail', args=[self.workspace.id, project.id]),
            data=json.dumps({'budget_amount': '5000.00', 'budget_currency': 'usd'}),
            content_type='application/json',
        )
        self.assertEqual(budget_update.status_code, 200)
        self.assertEqual(budget_update.json()['project']['budget_amount'], '5000.00')
        self.assertEqual(budget_update.json()['project']['budget_currency'], 'USD')

        invalid_budget = self.client.patch(
            reverse('project-detail', args=[self.workspace.id, project.id]),
            data=json.dumps({'budget_amount': '-10'}),
            content_type='application/json',
        )
        self.assertEqual(invalid_budget.status_code, 400)

        invalid_currency = self.client.patch(
            reverse('project-detail', args=[self.workspace.id, project.id]),
            data=json.dumps({'budget_currency': 'EUR'}),
            content_type='application/json',
        )
        self.assertEqual(invalid_currency.status_code, 400)

        create_expense = self.client.post(
            reverse('project-expense-list', args=[self.workspace.id, project.id]),
            data=json.dumps({'name': 'Design contractor', 'category': 'labor', 'amount': '1200.50', 'incurred_on': '2026-09-01'}),
            content_type='application/json',
        )
        self.assertEqual(create_expense.status_code, 201)
        expense_id = create_expense.json()['expense']['id']

        list_expenses = self.client.get(reverse('project-expense-list', args=[self.workspace.id, project.id]))
        self.assertEqual(list_expenses.status_code, 200)
        self.assertEqual(len(list_expenses.json()['expenses']), 1)
        self.assertEqual(list_expenses.json()['expenses'][0]['amount'], '1200.50')

        update_expense = self.client.patch(
            reverse('project-expense-detail', args=[self.workspace.id, project.id, expense_id]),
            data=json.dumps({'amount': '1500.00'}),
            content_type='application/json',
        )
        self.assertEqual(update_expense.status_code, 200)
        self.assertEqual(update_expense.json()['expense']['amount'], '1500.00')

        delete_expense = self.client.delete(reverse('project-expense-detail', args=[self.workspace.id, project.id, expense_id]))
        self.assertEqual(delete_expense.status_code, 200)
        self.assertEqual(self.client.get(reverse('project-expense-list', args=[self.workspace.id, project.id])).json()['expenses'], [])

    def test_owner_can_create_project_with_due_date(self):
        response = self.client.post(
            reverse('project-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Website refresh', 'description': 'Refresh the public site.', 'due_date': '2026-10-15'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['project']['due_date'], '2026-10-15')
        self.assertTrue(ActivityEvent.objects.filter(workspace=self.workspace, kind='project_created').exists())

        invalid_response = self.client.post(
            reverse('project-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Invalid date project', 'due_date': '15-10-2026'}),
            content_type='application/json',
        )
        self.assertEqual(invalid_response.status_code, 400)

    def test_calendar_event_can_be_updated_and_deleted(self):
        create = self.client.post(
            reverse('calendar-event-list', args=[self.workspace.id]),
            data=json.dumps({'title': 'Sync', 'start_at': '2026-09-02T10:00:00Z', 'end_at': '2026-09-02T10:30:00Z'}),
            content_type='application/json',
        )
        event_id = create.json()['event']['id']
        update = self.client.patch(
            reverse('calendar-event-detail', args=[self.workspace.id, event_id]),
            data=json.dumps({'title': 'Updated sync'}),
            content_type='application/json',
        )
        self.assertEqual(update.status_code, 200)
        self.assertEqual(update.json()['event']['title'], 'Updated sync')
        self.assertEqual(self.client.delete(reverse('calendar-event-detail', args=[self.workspace.id, event_id])).status_code, 200)

    def test_members_can_only_manage_their_own_calendar_events(self):
        teammate = User.objects.create_user(username='calendar-member@example.com', email='calendar-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=teammate, role='member')
        event = CalendarEvent.objects.create(
            workspace=self.workspace,
            title='Owner event',
            start_at=timezone.now() + timedelta(hours=1),
            end_at=timezone.now() + timedelta(hours=2),
            created_by=self.user,
        )
        self.client.force_login(teammate)
        denied_update = self.client.patch(
            reverse('calendar-event-detail', args=[self.workspace.id, event.id]),
            data=json.dumps({'title': 'Changed by member'}),
            content_type='application/json',
        )
        self.assertEqual(denied_update.status_code, 403)
        denied_delete = self.client.delete(reverse('calendar-event-detail', args=[self.workspace.id, event.id]))
        self.assertEqual(denied_delete.status_code, 403)


    def test_task_template_create_list_apply_and_delete(self):
        create = self.client.post(
            reverse('task-template-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Weekly ops', 'title': 'Run weekly ops', 'priority': 'normal', 'bucket': 'Backlog', 'recurrence': 'weekly'}),
            content_type='application/json',
        )
        self.assertEqual(create.status_code, 201)
        template_id = create.json()['task_template']['id']
        listing = self.client.get(reverse('task-template-list', args=[self.workspace.id]))
        self.assertEqual(len(listing.json()['task_templates']), 1)
        apply = self.client.post(reverse('task-template-apply', args=[self.workspace.id, template_id]))
        self.assertEqual(apply.status_code, 201)
        self.assertEqual(apply.json()['task']['title'], 'Run weekly ops')
        delete = self.client.delete(reverse('task-template-detail', args=[self.workspace.id, template_id]))
        self.assertEqual(delete.status_code, 200)

    def test_task_template_assignee_must_belong_to_the_workspace(self):
        outsider = User.objects.create_user(username='template-outsider@example.com', email='template-outsider@example.com', password='secure-pass-123')
        outsider_workspace = Workspace.objects.create(name='Outsider', slug='outsider')
        Membership.objects.create(workspace=outsider_workspace, user=outsider, role='owner')

        member = User.objects.create_user(username='template-member@example.com', email='template-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')

        # The template stores the assignee and stamps it onto every task it later
        # creates, so an id outside the workspace has to be refused up front.
        rejected = self.client.post(
            reverse('task-template-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Weekly ops', 'title': 'Run weekly ops', 'assignee_id': outsider.id}),
            content_type='application/json',
        )
        self.assertEqual(rejected.status_code, 404)
        self.assertEqual(TaskTemplate.objects.filter(workspace=self.workspace).count(), 0)

        accepted = self.client.post(
            reverse('task-template-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Weekly ops', 'title': 'Run weekly ops', 'assignee_id': member.id}),
            content_type='application/json',
        )
        self.assertEqual(accepted.status_code, 201)
        self.assertEqual(accepted.json()['task_template']['assignee_id'], member.id)

    def test_member_cannot_apply_a_task_template_that_assigns_someone_else(self):
        member = User.objects.create_user(username='template-apply-member@example.com', email='template-apply-member@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=member, role='member')
        create = self.client.post(
            reverse('task-template-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Hand off', 'title': 'Prep the deck', 'assignee_id': self.user.id}),
            content_type='application/json',
        )
        self.assertEqual(create.status_code, 201)
        template_id = create.json()['task_template']['id']

        # Members hold create_tasks by default but never assign_tasks. Applying a
        # template used to stamp the stored assignee onto a new task with only a
        # membership check, so a member could assign work to anyone.
        self.client.force_login(member)
        denied = self.client.post(reverse('task-template-apply', args=[self.workspace.id, template_id]))
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(Task.objects.filter(workspace=self.workspace).count(), 0)

    def test_revoked_manager_cannot_apply_a_task_template(self):
        manager = User.objects.create_user(username='template-apply-manager@example.com', email='template-apply-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        create = self.client.post(
            reverse('task-template-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Ops', 'title': 'Run the weekly ops'}),
            content_type='application/json',
        )
        self.assertEqual(create.status_code, 201)
        template_id = create.json()['task_template']['id']

        self.client.patch(
            reverse('member-detail', args=[self.workspace.id, manager.id]),
            data=json.dumps({'permissions': ['create_projects', 'manage_projects']}),
            content_type='application/json',
        )
        self.client.force_login(manager)
        denied = self.client.post(reverse('task-template-apply', args=[self.workspace.id, template_id]))
        self.assertEqual(denied.status_code, 403)

    def test_applied_task_template_issues_a_code_and_creation_history(self):
        create = self.client.post(
            reverse('task-template-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Ops', 'title': 'Run the weekly ops'}),
            content_type='application/json',
        )
        template_id = create.json()['task_template']['id']

        apply = self.client.post(reverse('task-template-apply', args=[self.workspace.id, template_id]))
        self.assertEqual(apply.status_code, 201)
        task = Task.objects.get(id=apply.json()['task']['id'])
        self.assertTrue(task.code)
        self.assertTrue(TaskCodeRegistry.objects.filter(workspace=self.workspace, code=task.code, task_id=task.id).exists())
        self.assertTrue(TaskChangeHistory.objects.filter(task=task, field='created').exists())

    def test_malformed_body_ids_are_rejected_with_400(self):
        # A non numeric id went straight into the ORM, so the ValueError came out
        # of the view and Django answered 500 for what is a bad request.
        cases = (
            ('workspace-task-list', {'title': 'Bad assignee', 'assignee_id': 'abc'}),
            ('workspace-task-list', {'title': 'Bad project', 'project_id': 'abc'}),
            ('risk-issue-list', {'kind': 'risk', 'title': 'Bad project', 'project_id': 'abc'}),
            ('follow-up-list', {'note': 'Bad task', 'task_id': 'abc'}),
        )
        for url_name, body in cases:
            with self.subTest(url_name=url_name, body=body):
                response = self.client.post(
                    reverse(url_name, args=[self.workspace.id]),
                    data=json.dumps(body),
                    content_type='application/json',
                )
                self.assertEqual(response.status_code, 400)

    def test_project_template_create_list_apply_and_delete(self):
        create = self.client.post(
            reverse('project-template-list', args=[self.workspace.id]),
            data=json.dumps({'name': 'Launch playbook', 'project_name': 'Product launch', 'description': 'Run a launch', 'due_days': 21}),
            content_type='application/json',
        )
        self.assertEqual(create.status_code, 201)
        template_id = create.json()['project_template']['id']
        listing = self.client.get(reverse('project-template-list', args=[self.workspace.id]))
        self.assertEqual(len(listing.json()['project_templates']), 1)
        apply = self.client.post(reverse('project-template-apply', args=[self.workspace.id, template_id]))
        self.assertEqual(apply.status_code, 201)
        self.assertEqual(apply.json()['project']['name'], 'Product launch')
        delete = self.client.delete(reverse('project-template-detail', args=[self.workspace.id, template_id]))
        self.assertEqual(delete.status_code, 200)
class ExecutionFoundationApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='lead@example.com', email='lead@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='executor@example.com', email='executor@example.com', password='secure-pass-123')
        self.supporter = User.objects.create_user(username='support@example.com', email='support@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Delivery', slug='delivery')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        Membership.objects.create(workspace=self.workspace, user=self.supporter, role='member')
        self.client.force_login(self.owner)

    def create_task(self, **overrides):
        payload = {'title': 'Delivery task', **overrides}
        return self.client.post(reverse('task-list'), data=json.dumps(payload), content_type='application/json', HTTP_X_WORKSPACE_ID=str(self.workspace.id))

    def test_project_execution_configuration_round_trip(self):
        response = self.client.post(reverse('project-list', args=[self.workspace.id]), data=json.dumps({
            'name': 'Q4 launch', 'start_date': '2026-10-01', 'end_date': '2026-12-15',
            'timezone': 'America/New_York', 'week_anchor_date': '2026-09-28',
            'due_soon_days': 10, 'configuration': {'reporting_currency': 'GBP'},
        }), content_type='application/json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['project']['configuration']['reporting_currency'], 'GBP')
        self.assertEqual(response.json()['project']['timezone'], 'America/New_York')

    def test_task_code_is_generated_unique_and_not_reused_after_hard_delete(self):
        first = self.create_task().json()['task']
        self.client.delete(f"{reverse('task-detail', args=[first['id']])}?permanent=true")
        second = self.create_task(title='Second task').json()['task']
        self.assertNotEqual(first['task_code'], second['task_code'])
        self.assertTrue(TaskCodeRegistry.objects.filter(workspace=self.workspace, code=first['task_code']).exists())

    def test_task_validation_rules(self):
        invalid_range = self.create_task(start_date='2026-09-10', due_date='2026-09-09')
        self.assertEqual(invalid_range.status_code, 400)
        blocked = self.create_task(title='Blocked', status='blocked')
        self.assertEqual(blocked.status_code, 400)
        progress = self.create_task(title='Bad progress', progress_percent=101)
        self.assertEqual(progress.status_code, 400)
        completed = self.create_task(title='Complete', status='done')
        self.assertEqual(completed.status_code, 201)
        self.assertEqual(completed.json()['task']['progress_percent'], 100)

    def test_normalized_supporters_and_lookup_values(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        lookup_response = self.client.post(reverse('lookup-value-list', args=[self.workspace.id]), data=json.dumps({'kind': 'workstream', 'name': 'Engineering', 'project_id': project.id}), content_type='application/json')
        self.assertEqual(lookup_response.status_code, 201)
        lookup_id = lookup_response.json()['lookup_value']['id']
        response = self.create_task(project_id=project.id, workstream_id=lookup_id, supporter_ids=[self.supporter.id])
        self.assertEqual(response.status_code, 201)
        task = Task.objects.get(id=response.json()['task']['id'])
        self.assertTrue(TaskSupporter.objects.filter(task=task, user=self.supporter).exists())
        self.assertEqual(task.workstream_ref_id, lookup_id)

    def test_task_filtering_pagination_sorting_and_operations_scope(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch', due_soon_days=30)
        operation = self.create_task(title='Operations alpha', assignee_id=self.member.id, supporter_ids=[self.supporter.id], due_date=(timezone.localdate() - timedelta(days=1)).isoformat()).json()['task']
        self.create_task(title='Project beta', project_id=project.id, priority='high')
        response = self.client.get(reverse('workspace-task-list', args=[self.workspace.id]), {'scope': 'operations', 'owner': self.member.id, 'supporter': self.supporter.id, 'overdue': 'true', 'search': 'alpha', 'sort': 'title', 'page_size': 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['tasks']], [operation['id']])
        self.assertEqual(response.json()['pagination']['total_items'], 1)

    def test_team_task_page_includes_accurate_summary_counts(self):
        overdue = self.create_task(
            title='Unowned overdue',
            due_date=(timezone.localdate() - timedelta(days=2)).isoformat(),
            priority='high',
        ).json()['task']
        blocked = self.create_task(
            title='Blocked delivery',
            assignee_id=self.member.id,
            status='blocked',
            blocker_details='Waiting for sign-off',
            due_date=(timezone.localdate() + timedelta(days=2)).isoformat(),
            estimate_minutes=120,
        ).json()['task']
        self.create_task(title='Finished', assignee_id=self.member.id, status='done', estimate_minutes=60)
        self.create_task(title='Cancelled', assignee_id=self.member.id, status='cancelled')

        response = self.client.get(
            reverse('workspace-task-list', args=[self.workspace.id]),
            {'scope': 'operations', 'summary': 'true', 'terminal': 'open', 'sort': 'attention', 'page_size': 2},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['pagination']['total_items'], 2)
        self.assertEqual([task['id'] for task in payload['tasks']], [blocked['id'], overdue['id']])
        self.assertEqual(payload['summary']['counts'], {
            'open': 2,
            'blocked': 1,
            'overdue': 1,
            'unassigned': 1,
        })
        owner_row = next(row for row in payload['summary']['by_owner'] if row['assignee_id'] == self.member.id)
        unassigned_row = next(row for row in payload['summary']['by_owner'] if row['assignee_id'] is None)
        self.assertEqual(owner_row['open'], 1)
        self.assertEqual(owner_row['blocked'], 1)
        self.assertEqual(owner_row['completed'], 1)
        self.assertEqual(owner_row['tracked'], 2)
        self.assertEqual(owner_row['estimated_minutes'], 120)
        self.assertEqual(owner_row['estimated_open'], 1)
        self.assertEqual(unassigned_row['open'], 1)
        self.assertEqual(unassigned_row['overdue'], 1)

    def test_owner_changes_are_recorded_with_values_and_actor(self):
        task_id = self.create_task(assignee_id=self.member.id).json()['task']['id']
        response = self.client.patch(reverse('task-detail', args=[task_id]), data=json.dumps({'priority': 'high', 'progress_percent': 40}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        changes = TaskChangeHistory.objects.filter(task_id=task_id)
        self.assertTrue(changes.filter(field='priority', previous_value='normal', new_value='high', actor=self.owner).exists())
        self.assertTrue(changes.filter(field='progress_percent', previous_value=0, new_value=40).exists())

    def test_task_owner_can_update_execution_but_supporter_cannot(self):
        task_id = self.create_task(assignee_id=self.member.id, supporter_ids=[self.supporter.id]).json()['task']['id']
        self.client.force_login(self.member)
        allowed = self.client.patch(reverse('task-detail', args=[task_id]), data=json.dumps({'progress_percent': 25}), content_type='application/json')
        self.assertEqual(allowed.status_code, 200)
        denied_ownership = self.client.patch(reverse('task-detail', args=[task_id]), data=json.dumps({'assignee_id': self.supporter.id}), content_type='application/json')
        self.assertEqual(denied_ownership.status_code, 403)
        self.client.force_login(self.supporter)
        denied_execution = self.client.patch(reverse('task-detail', args=[task_id]), data=json.dumps({'progress_percent': 50}), content_type='application/json')
        self.assertEqual(denied_execution.status_code, 403)

    def test_authenticated_risk_issue_api_and_permissions(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        task = Task.objects.create(workspace=self.workspace, project_ref=project, title='Contact supplier')
        expense = ProjectExpense.objects.create(project=project, name='Supplier deposit', amount='100.00')
        response = self.client.post(reverse('risk-issue-list', args=[self.workspace.id]), data=json.dumps({'project_id': project.id, 'kind': 'risk', 'title': 'Supplier delay', 'severity': 'high', 'likelihood': 4, 'impact': 5, 'mitigation': 'Confirm an alternate supplier.', 'escalation': 'Escalate to the sponsor after two days.', 'task_id': task.id, 'expense_id': expense.id, 'owner_id': self.member.id, 'due': '2026-10-01'}), content_type='application/json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['record']['likelihood'], 4)
        self.assertEqual(response.json()['record']['task_id'], task.id)
        self.assertEqual(response.json()['record']['expense_id'], expense.id)
        record_id = response.json()['record']['id']
        self.client.force_login(self.supporter)
        self.assertEqual(self.client.get(reverse('risk-issue-list', args=[self.workspace.id]), {'project_id': project.id}).status_code, 200)
        denied = self.client.patch(reverse('risk-issue-detail', args=[self.workspace.id, record_id]), data=json.dumps({'status': 'mitigated'}), content_type='application/json')
        self.assertEqual(denied.status_code, 403)
        self.client.force_login(self.member)
        allowed = self.client.patch(reverse('risk-issue-detail', args=[self.workspace.id, record_id]), data=json.dumps({'status': 'mitigated'}), content_type='application/json')
        self.assertEqual(allowed.status_code, 200)

    def test_project_operational_records_enforce_leader_financial_access(self):
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        task = Task.objects.create(workspace=self.workspace, project_ref=project, title='Install equipment')
        expense_url = reverse('project-expense-list', args=[self.workspace.id, project.id])
        resource_url = reverse('project-resource-list', args=[self.workspace.id, project.id])
        self.client.force_login(self.member)
        self.assertEqual(self.client.post(expense_url, data=json.dumps({'name': 'Laptop', 'amount': '1200'}), content_type='application/json').status_code, 403)
        self.assertEqual(self.client.post(resource_url, data=json.dumps({'name': 'Designer'}), content_type='application/json').status_code, 403)
        self.client.force_login(self.owner)
        expense = self.client.post(expense_url, data=json.dumps({'name': 'Laptop', 'amount': '1200', 'is_committed': True, 'receipt_url': 'https://example.com/receipt'}), content_type='application/json')
        self.assertEqual(expense.status_code, 201)
        self.assertTrue(expense.json()['expense']['is_committed'])
        resource = self.client.post(resource_url, data=json.dumps({'name': 'Designer', 'resource_type': 'person', 'role': 'Design lead', 'capacity_percent': 60, 'allocation_percent': 80, 'task_id': task.id, 'file_url': 'https://example.com/brief'}), content_type='application/json')
        self.assertEqual(resource.status_code, 201)
        self.assertEqual(resource.json()['resource']['task_id'], task.id)
        self.assertEqual(resource.json()['resource']['allocation_percent'], 80)


class ProjectScopeIsolationTests(TestCase):
    """A workspace leader must not reach another workspace's project records.

    The permission check only ever proves the caller leads the workspace named in
    the URL, so every nested lookup has to be tied back to that same workspace.
    """

    def setUp(self):
        self.outsider = User.objects.create_user(username='outsider@example.com', email='outsider@example.com', password='secure-pass-123')
        self.outsider_workspace = Workspace.objects.create(name='Outsider', slug='outsider')
        Membership.objects.create(workspace=self.outsider_workspace, user=self.outsider, role='owner')

        owner = User.objects.create_user(username='holder@example.com', email='holder@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Holder', slug='holder')
        Membership.objects.create(workspace=self.workspace, user=owner, role='owner')
        self.project = Project.objects.create(workspace=self.workspace, name='Confidential')
        self.resource = ProjectResource.objects.create(project=self.project, name='Budget sheet', resource_type='person')
        self.stakeholder = ProjectStakeholder.objects.create(project=self.project, name='Client contact')
        self.expense = ProjectExpense.objects.create(project=self.project, name='Retainer', amount='999.00', category='other')

        self.client.login(username='outsider@example.com', password='secure-pass-123')

    def test_leader_cannot_archive_another_workspaces_project_records(self):
        # Their own workspace id (which they do lead) paired with the other
        # workspace's project and record ids.
        cases = [
            ('project-resource-detail', self.resource, ProjectResource),
            ('project-stakeholder-detail', self.stakeholder, ProjectStakeholder),
            ('project-expense-detail', self.expense, ProjectExpense),
        ]
        for route, record, model in cases:
            with self.subTest(route=route):
                response = self.client.delete(
                    reverse(route, args=[self.outsider_workspace.id, self.project.id, record.id])
                )
                self.assertEqual(response.status_code, 404)
                self.assertTrue(model.objects.get(id=record.id).is_active)

    def test_non_member_cannot_tell_an_existing_project_from_a_missing_one(self):
        # Both answers must be 403; a 404 for one and 403 for the other would
        # reveal which project ids exist in a workspace the caller cannot see.
        for route in ('project-resource-list', 'project-stakeholder-list', 'project-expense-list'):
            with self.subTest(route=route):
                existing = self.client.get(reverse(route, args=[self.workspace.id, self.project.id]))
                missing = self.client.get(reverse(route, args=[self.workspace.id, 99999]))
                self.assertEqual(existing.status_code, 403)
                self.assertEqual(missing.status_code, 403)


class AuthenticationApiTests(TestCase):
    def test_authenticated_user_can_discover_pending_invitations_for_their_email(self):
        owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=workspace, user=owner, role='owner')
        invitation = WorkspaceInvitation.objects.create(workspace=workspace, email='invitee@example.com', invited_by=owner, role='member')
        invitee = User.objects.create_user(username='invitee@example.com', email='invitee@example.com', password='secure-pass-123')
        self.client.force_login(invitee)
        response = self.client.get(reverse('auth-me'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['user']['pending_invitations'][0]['id'], invitation.id)

    def test_signup_creates_user_workspace_and_session(self):
        response = self.client.post(
            reverse('auth-me'),
            data=json.dumps({'email': 'owner@example.com', 'password': 'secure-pass-123', 'workspace_name': 'Northstar'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()['authenticated'])
        self.assertEqual(response.json()['user']['workspaces'][0]['role'], 'owner')

    def test_signup_rejects_invalid_email_and_weak_password(self):
        invalid_email = self.client.post(
            reverse('auth-me'),
            data=json.dumps({'email': 'not-an-email', 'password': 'secure-pass-123'}),
            content_type='application/json',
        )
        self.assertEqual(invalid_email.status_code, 400)
        weak_password = self.client.post(
            reverse('auth-me'),
            data=json.dumps({'email': 'new-owner@example.com', 'password': 'password'}),
            content_type='application/json',
        )
        self.assertEqual(weak_password.status_code, 400)
        similar_password = self.client.post(
            reverse('auth-me'),
            data=json.dumps({'email': 'similar-owner@example.com', 'password': 'similar-owner@example.com-123'}),
            content_type='application/json',
        )
        self.assertEqual(similar_password.status_code, 400)

    def test_signup_rejects_oversized_profile_fields(self):
        response = self.client.post(
            reverse('auth-me'),
            data=json.dumps({'email': 'new-owner@example.com', 'password': 'secure-pass-123', 'first_name': 'x' * 151}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_login_rejects_invalid_credentials(self):
        User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        response = self.client.post(
            reverse('auth-login'),
            data=json.dumps({'email': 'member@example.com', 'password': 'wrong-password'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 401)

    def test_me_reports_anonymous_state(self):
        response = self.client.get(reverse('auth-me'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['authenticated'])

    def test_logout_clears_authenticated_session(self):
        user = User.objects.create_user(username='logout@example.com', email='logout@example.com', password='secure-pass-123')
        self.client.login(username=user.username, password='secure-pass-123')
        response = self.client.post(reverse('auth-logout'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['authenticated'])
        self.assertFalse(self.client.get(reverse('auth-me')).json()['authenticated'])

    @override_settings(AXES_ENABLED=True)
    def test_repeated_failures_lock_the_account_out(self):
        User.objects.create_user(username='target@example.com', email='target@example.com', password='secure-pass-123')
        url = reverse('auth-login')
        attempt = lambda password: self.client.post(
            url, data=json.dumps({'email': 'target@example.com', 'password': password}), content_type='application/json',
        )

        # django-axes permits AXES_FAILURE_LIMIT - 1 failures and locks on the
        # attempt that would reach the limit, so the last one here is already
        # refused rather than merely rejected as a bad password.
        for _ in range(settings.AXES_FAILURE_LIMIT - 1):
            self.assertEqual(attempt('wrong-password').status_code, 401)
        self.assertEqual(attempt('wrong-password').status_code, 429)

        # Once locked, no password is checked at all - even the correct one.
        locked = attempt('secure-pass-123')
        self.assertEqual(locked.status_code, 429)
        self.assertIn('Too many failed sign-in attempts', locked.json()['error'])

    @override_settings(AXES_ENABLED=True)
    def test_a_successful_sign_in_clears_earlier_failures(self):
        User.objects.create_user(username='recover@example.com', email='recover@example.com', password='secure-pass-123')
        url = reverse('auth-login')
        attempt = lambda password: self.client.post(
            url, data=json.dumps({'email': 'recover@example.com', 'password': password}), content_type='application/json',
        )

        for _ in range(settings.AXES_FAILURE_LIMIT - 2):
            self.assertEqual(attempt('wrong-password').status_code, 401)
        self.assertEqual(attempt('secure-pass-123').status_code, 200)

        # AXES_RESET_ON_SUCCESS zeroes the counter, so someone who mistypes once
        # more after signing in successfully is not immediately locked out.
        self.assertEqual(attempt('wrong-password').status_code, 401)
        self.assertEqual(attempt('secure-pass-123').status_code, 200)

    def test_auth_response_allows_google_popup_communication(self):
        response = self.client.get(reverse('auth-csrf'))
        self.assertEqual(response.headers['Cross-Origin-Opener-Policy'], 'same-origin-allow-popups')

    @override_settings(GOOGLE_OAUTH_CLIENT_ID='')
    def test_google_sign_in_is_disabled_without_a_client_id(self):
        response = self.client.post(reverse('auth-google'), data=json.dumps({'credential': 'anything'}), content_type='application/json')
        self.assertEqual(response.status_code, 503)

    @override_settings(GOOGLE_OAUTH_CLIENT_ID='test-client-id')
    def test_google_sign_in_creates_a_new_user_and_workspace(self):
        token_info = {'aud': 'test-client-id', 'email': 'googler@example.com', 'email_verified': 'true', 'given_name': 'Gina'}
        with mock.patch('tasks.auth_views.urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(token_info).encode()
            response = self.client.post(
                reverse('auth-google'),
                data=json.dumps({'credential': 'a-valid-looking-token', 'workspace_name': 'Gina Co'}),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['authenticated'])
        user = User.objects.get(email='googler@example.com')
        self.assertEqual(user.first_name, 'Gina')
        self.assertTrue(Membership.objects.filter(user=user, role='owner').exists())

    @override_settings(GOOGLE_OAUTH_CLIENT_ID='test-client-id')
    def test_google_sign_in_rejects_mismatched_audience(self):
        with mock.patch('tasks.auth_views.urllib.request.urlopen') as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({'aud': 'someone-else', 'email': 'x@example.com', 'email_verified': 'true'}).encode()
            response = self.client.post(reverse('auth-google'), data=json.dumps({'credential': 'token'}), content_type='application/json')
        self.assertEqual(response.status_code, 401)

    @override_settings(VAPID_PUBLIC_KEY='', VAPID_PRIVATE_KEY='', WEB_PUSH_CONFIGURED=False)
    def test_push_public_key_reports_unconfigured_by_default(self):
        response = self.client.get(reverse('push-public-key'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['configured'])
        self.assertEqual(response.json()['public_key'], '')

    def test_push_subscription_requires_authentication(self):
        response = self.client.post(reverse('push-subscription-list'), data=json.dumps({'endpoint': 'https://push.example.com/x'}), content_type='application/json')
        self.assertEqual(response.status_code, 401)

    def test_push_subscription_create_and_delete(self):
        user = User.objects.create_user(username='pusher@example.com', email='pusher@example.com', password='secure-pass-123')
        self.client.login(username=user.username, password='secure-pass-123')
        create_response = self.client.post(
            reverse('push-subscription-list'),
            data=json.dumps({'endpoint': 'https://push.example.com/abc', 'keys': {'p256dh': 'key1', 'auth': 'key2'}}),
            content_type='application/json',
        )
        self.assertEqual(create_response.status_code, 201)
        self.assertTrue(PushSubscription.objects.filter(user=user, endpoint='https://push.example.com/abc').exists())

        delete_response = self.client.delete(
            reverse('push-subscription-list'),
            data=json.dumps({'endpoint': 'https://push.example.com/abc'}),
            content_type='application/json',
        )
        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(PushSubscription.objects.filter(user=user, endpoint='https://push.example.com/abc').exists())


class WorkShiftApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='clock@example.com', email='clock@example.com', password='secure-pass-123')
        self.other = User.objects.create_user(username='mate@example.com', email='mate@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar-clock')
        Membership.objects.create(workspace=self.workspace, user=self.user, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.other, role='member')
        self.client.login(username='clock@example.com', password='secure-pass-123')
        self.url = reverse('work-shift-list', args=[self.workspace.id])

    def post(self, action, **extra):
        return self.client.post(self.url, data=json.dumps({'action': action, **extra}), content_type='application/json')

    def test_clock_in_then_out_records_worked_time(self):
        response = self.post('clock_in')
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()['work_shift']['is_open'])

        shift = WorkShift.objects.get(user=self.user)
        shift.started_at = timezone.now() - timedelta(hours=2)
        shift.save(update_fields=['started_at'])

        out_response = self.post('clock_out')
        self.assertEqual(out_response.status_code, 200)
        payload = out_response.json()['work_shift']
        self.assertFalse(payload['is_open'])
        self.assertGreaterEqual(payload['worked_seconds'], 7190)
        self.assertTrue(ActivityEvent.objects.filter(workspace=self.workspace, kind='clocked_out').exists())

    def test_break_time_is_excluded_from_worked_seconds(self):
        self.post('clock_in')
        shift = WorkShift.objects.get(user=self.user)
        shift.started_at = timezone.now() - timedelta(hours=1)
        shift.save(update_fields=['started_at'])

        self.assertEqual(self.post('start_break').status_code, 200)
        shift.refresh_from_db()
        shift.break_started_at = timezone.now() - timedelta(minutes=15)
        shift.save(update_fields=['break_started_at'])

        resume = self.post('end_break')
        self.assertEqual(resume.status_code, 200)
        self.assertFalse(resume.json()['work_shift']['is_on_break'])

        payload = self.post('clock_out').json()['work_shift']
        self.assertGreaterEqual(payload['break_seconds'], 890)
        self.assertLess(payload['worked_seconds'], 2760)

    def test_double_clock_in_is_rejected(self):
        self.assertEqual(self.post('clock_in').status_code, 201)
        self.assertEqual(self.post('clock_in').status_code, 409)

    def test_clock_out_without_open_shift_is_rejected(self):
        self.assertEqual(self.post('clock_out').status_code, 409)
        self.assertEqual(self.post('end_break').status_code, 409)

    def test_unknown_action_is_rejected(self):
        self.assertEqual(self.post('nap').status_code, 400)

    def test_list_returns_todays_workspace_shifts(self):
        self.post('clock_in')
        self.client.force_login(self.other)
        self.post('clock_in')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['work_shifts']), 2)

        mine = self.client.get(f'{self.url}?mine=1')
        self.assertEqual(len(mine.json()['work_shifts']), 1)
        self.assertEqual(mine.json()['work_shifts'][0]['user_id'], self.other.id)

    def test_non_member_cannot_clock_in(self):
        outsider = User.objects.create_user(username='out@example.com', email='out@example.com', password='secure-pass-123')
        self.client.force_login(outsider)
        self.assertEqual(self.post('clock_in').status_code, 403)

    def test_invalid_date_filter_is_rejected(self):
        self.assertEqual(self.client.get(f'{self.url}?date=notadate').status_code, 400)

    def test_open_break_is_banked_only_in_total(self):
        self.post('clock_in')
        self.post('start_break')
        shift = WorkShift.objects.get(user=self.user)
        shift.break_started_at = timezone.now() - timedelta(minutes=10)
        shift.save(update_fields=['break_started_at'])

        payload = self.client.get(f'{self.url}?mine=1').json()['work_shifts'][0]
        self.assertTrue(payload['is_on_break'])
        self.assertEqual(payload['break_seconds'], 0)
        self.assertGreaterEqual(payload['break_seconds_total'], 590)

    def test_break_preset_is_recorded_and_cleared(self):
        self.post('clock_in')
        response = self.post('start_break', minutes=30)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['work_shift']['break_plan_minutes'], 30)

        resumed = self.post('end_break')
        self.assertEqual(resumed.json()['work_shift']['break_plan_minutes'], 0)

        self.assertEqual(self.post('start_break', minutes=60).json()['work_shift']['break_plan_minutes'], 60)
        self.assertEqual(self.post('clock_out').json()['work_shift']['break_plan_minutes'], 0)

    def test_break_preset_must_be_a_supported_length(self):
        self.post('clock_in')
        response = self.post('start_break', minutes=45)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(WorkShift.objects.get(user=self.user).is_on_break)

    def test_open_ended_break_is_still_allowed(self):
        self.post('clock_in')
        response = self.post('start_break')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['work_shift']['break_plan_minutes'], 0)

    def test_report_summary_includes_time_clock_totals(self):
        self.post('clock_in')
        shift = WorkShift.objects.get(user=self.user)
        shift.started_at = timezone.now() - timedelta(hours=3)
        shift.save(update_fields=['started_at'])
        self.post('clock_out')

        response = self.client.get(reverse('report-summary', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        time_clock = response.json()['summary']['time_clock']
        self.assertEqual(time_clock['shift_count'], 1)
        self.assertEqual(time_clock['open_shifts'], 0)
        self.assertGreaterEqual(time_clock['total_seconds'], 10790)
        self.assertEqual(time_clock['by_member'][0]['user_id'], self.user.id)
        self.assertEqual(time_clock['by_member'][0]['day_count'], 1)
        self.assertEqual(len(time_clock['recent']), 1)

    def test_report_summary_time_clock_respects_range(self):
        old_shift = WorkShift.objects.create(
            workspace=self.workspace,
            user=self.user,
            date=timezone.localdate() - timedelta(days=40),
            started_at=timezone.now() - timedelta(days=40),
            ended_at=timezone.now() - timedelta(days=40) + timedelta(hours=4),
        )
        self.assertFalse(old_shift.is_open)

        all_time = self.client.get(reverse('report-summary', args=[self.workspace.id])).json()['summary']['time_clock']
        self.assertEqual(all_time['shift_count'], 1)

        this_week = self.client.get(f"{reverse('report-summary', args=[self.workspace.id])}?range=week").json()['summary']['time_clock']
        self.assertEqual(this_week['shift_count'], 0)
        self.assertEqual(this_week['total_seconds'], 0)
        self.assertEqual(this_week['average_seconds'], 0)

    def test_report_summary_time_clock_accepts_quarter_and_year(self):
        WorkShift.objects.create(
            workspace=self.workspace, user=self.user,
            date=timezone.localdate(), started_at=timezone.now() - timedelta(hours=1),
            ended_at=timezone.now(),
        )
        old_shift = WorkShift.objects.create(
            workspace=self.workspace, user=self.user,
            date=timezone.localdate().replace(year=timezone.localdate().year - 1),
            started_at=timezone.now() - timedelta(days=400),
            ended_at=timezone.now() - timedelta(days=400) + timedelta(hours=1),
        )
        self.assertFalse(old_shift.is_open)

        this_year = self.client.get(f"{reverse('report-summary', args=[self.workspace.id])}?range=year").json()['summary']['time_clock']
        self.assertEqual(this_year['shift_count'], 1)

        this_quarter = self.client.get(f"{reverse('report-summary', args=[self.workspace.id])}?range=quarter").json()['summary']['time_clock']
        self.assertEqual(this_quarter['shift_count'], 1)

    def test_report_summary_time_clock_filters_by_member_and_paginates(self):
        for index in range(3):
            WorkShift.objects.create(
                workspace=self.workspace, user=self.user,
                date=timezone.localdate() - timedelta(days=index),
                started_at=timezone.now() - timedelta(days=index, hours=1),
                ended_at=timezone.now() - timedelta(days=index),
            )
        WorkShift.objects.create(
            workspace=self.workspace, user=self.other,
            date=timezone.localdate(), started_at=timezone.now() - timedelta(hours=1),
            ended_at=timezone.now(),
        )

        base_url = reverse('report-summary', args=[self.workspace.id])
        everyone = self.client.get(base_url).json()['summary']['time_clock']
        self.assertEqual(everyone['shift_count'], 4)

        mine = self.client.get(f'{base_url}?shift_user_id={self.user.id}').json()['summary']['time_clock']
        self.assertEqual(mine['shift_count'], 3)
        self.assertTrue(all(shift['user_name'] for shift in mine['recent']))
        self.assertEqual(len(mine['by_member']), 1)
        self.assertEqual(mine['by_member'][0]['user_id'], self.user.id)

        page_one = self.client.get(f'{base_url}?shift_user_id={self.user.id}&shift_page=1').json()['summary']['time_clock']
        self.assertEqual(len(page_one['recent']), 3)
        self.assertEqual(page_one['recent_pagination']['total_count'], 3)
        self.assertEqual(page_one['recent_pagination']['total_pages'], 1)

        invalid_user = self.client.get(f'{base_url}?shift_user_id=not-a-number')
        self.assertEqual(invalid_user.status_code, 400)
        invalid_page = self.client.get(f'{base_url}?shift_page=not-a-number')
        self.assertEqual(invalid_page.status_code, 400)

    def test_report_summary_time_clock_pagination_defaults_to_twenty(self):
        for index in range(25):
            WorkShift.objects.create(
                workspace=self.workspace, user=self.user,
                date=timezone.localdate() - timedelta(days=index),
                started_at=timezone.now() - timedelta(days=index, hours=1),
                ended_at=timezone.now() - timedelta(days=index),
            )
        summary = self.client.get(reverse('report-summary', args=[self.workspace.id])).json()['summary']['time_clock']
        self.assertEqual(len(summary['recent']), 10)
        self.assertEqual(summary['recent_pagination']['page_size'], 10)
        self.assertEqual(summary['recent_pagination']['total_count'], 25)
        self.assertEqual(summary['recent_pagination']['total_pages'], 3)


class TaskDependencyApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='dep@example.com', email='dep@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Dependencies', slug='dependencies')
        Membership.objects.create(workspace=self.workspace, user=self.user, role='owner')
        self.client.login(username='dep@example.com', password='secure-pass-123')
        self.blocker = Task.objects.create(workspace=self.workspace, title='Ship the API', assignee=self.user)
        self.blocked = Task.objects.create(workspace=self.workspace, title='Write the docs', assignee=self.user)

    def patch_task(self, task, payload):
        return self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )

    def test_set_and_clear_dependencies(self):
        response = self.patch_task(self.blocked, {'blocked_by_ids': [self.blocker.id]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['task']['blocked_by_ids'], [self.blocker.id])
        self.assertTrue(response.json()['task']['is_blocked_by_dependency'])

        blocker_view = self.client.get(reverse('task-detail', args=[self.blocker.id])).json()['task']
        self.assertEqual(blocker_view['blocking_ids'], [self.blocked.id])

        cleared = self.patch_task(self.blocked, {'blocked_by_ids': []})
        self.assertEqual(cleared.json()['task']['blocked_by_ids'], [])
        self.assertFalse(cleared.json()['task']['is_blocked_by_dependency'])

    def test_completed_blocker_stops_blocking(self):
        self.patch_task(self.blocked, {'blocked_by_ids': [self.blocker.id]})
        self.patch_task(self.blocker, {'status': 'done'})
        refreshed = self.client.get(reverse('task-detail', args=[self.blocked.id])).json()['task']
        self.assertEqual(refreshed['blocked_by_ids'], [self.blocker.id])
        self.assertFalse(refreshed['is_blocked_by_dependency'])

    def test_cancelled_blockers_are_hidden(self):
        self.patch_task(self.blocked, {'blocked_by_ids': [self.blocker.id]})
        self.patch_task(self.blocker, {'status': 'cancelled'})
        refreshed = self.client.get(reverse('task-detail', args=[self.blocked.id])).json()['task']
        self.assertEqual(refreshed['blocked_by_ids'], [])

    def test_archived_blockers_are_hidden(self):
        self.patch_task(self.blocked, {'blocked_by_ids': [self.blocker.id]})
        self.patch_task(self.blocker, {'state': 'archived'})
        refreshed = self.client.get(reverse('task-detail', args=[self.blocked.id])).json()['task']
        self.assertEqual(refreshed['blocked_by_ids'], [])

    def test_task_cannot_depend_on_itself(self):
        response = self.patch_task(self.blocked, {'blocked_by_ids': [self.blocked.id]})
        self.assertEqual(response.status_code, 400)
        self.assertIn('itself', response.json()['error'])

    def test_direct_cycle_is_rejected(self):
        self.patch_task(self.blocked, {'blocked_by_ids': [self.blocker.id]})
        response = self.patch_task(self.blocker, {'blocked_by_ids': [self.blocked.id]})
        self.assertEqual(response.status_code, 400)
        self.assertIn('circular', response.json()['error'])

    def test_cross_workspace_dependency_is_rejected(self):
        other_workspace = Workspace.objects.create(name='Other', slug='other-dep')
        outsider = Task.objects.create(workspace=other_workspace, title='Not yours')
        response = self.patch_task(self.blocked, {'blocked_by_ids': [outsider.id]})
        self.assertEqual(response.status_code, 404)

    def test_task_list_query_count_is_flat(self):
        """Dependency fields must come from the prefetch cache, not one query per task."""
        def count_queries():
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(reverse('task-list'), HTTP_X_WORKSPACE_ID=str(self.workspace.id))
                self.assertEqual(response.status_code, 200)
            return len(captured)

        # Warm LastSeenMiddleware's throttle first. It stamps last_seen_at at
        # most once per refresh window, so counting a cold request would measure
        # that one-off write rather than the per-request cost guarded here.
        self.client.get(reverse('task-list'), HTTP_X_WORKSPACE_ID=str(self.workspace.id))
        baseline = count_queries()
        for index in range(20):
            filler = Task.objects.create(workspace=self.workspace, title=f'Filler {index}', assignee=self.user)
            filler.blocked_by.add(self.blocker)
        self.assertEqual(count_queries(), baseline, 'task list query count grew with the number of tasks')


class WorkspaceWebhookApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='hookowner@example.com', email='hookowner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='hookmember@example.com', email='hookmember@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Hooks', slug='hooks')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.client.login(username='hookowner@example.com', password='secure-pass-123')

    def create_webhook(self, **overrides):
        payload = {'kind': 'teams', 'url': 'https://example.com/hook', 'label': 'Team channel'}
        payload.update(overrides)
        return self.client.post(
            reverse('workspace-webhook-list', args=[self.workspace.id]),
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )

    def test_create_list_and_delete_webhook(self):
        created = self.create_webhook()
        self.assertEqual(created.status_code, 201)
        webhook_id = created.json()['webhook']['id']

        listed = self.client.get(reverse('workspace-webhook-list', args=[self.workspace.id]))
        self.assertEqual(len(listed.json()['webhooks']), 1)

        deleted = self.client.delete(reverse('workspace-webhook-detail', args=[self.workspace.id, webhook_id]))
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(WorkspaceWebhook.objects.count(), 0)

    def test_webhook_url_must_be_https(self):
        self.assertEqual(self.create_webhook(url='http://example.com/insecure').status_code, 400)

    def test_webhook_kind_is_validated(self):
        self.assertEqual(self.create_webhook(kind='carrier-pigeon').status_code, 400)

    def test_members_cannot_manage_webhooks(self):
        self.client.logout()
        self.client.login(username='hookmember@example.com', password='secure-pass-123')
        self.assertEqual(self.create_webhook().status_code, 403)

    def test_webhook_can_be_disabled(self):
        webhook_id = self.create_webhook().json()['webhook']['id']
        response = self.client.patch(
            reverse('workspace-webhook-detail', args=[self.workspace.id, webhook_id]),
            data=json.dumps({'is_active': False}),
            content_type='application/json',
        )
        self.assertFalse(response.json()['webhook']['is_active'])

    def test_events_are_queued_for_active_webhooks_only(self):
        active = WorkspaceWebhook.objects.create(workspace=self.workspace, kind='teams', url='https://example.com/on')
        WorkspaceWebhook.objects.create(workspace=self.workspace, kind='slack', url='https://example.com/off', is_active=False)

        notify_workspace_webhooks(self.workspace.id, 'task_status', 'Task moved', 'Now in review', target_type='task', target_id='7')

        queued = list(WebhookDelivery.objects.all())
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0].webhook_id, active.id)
        self.assertEqual(queued[0].title, 'Task moved')
        self.assertEqual(queued[0].status, 'pending')

    def test_creating_a_notification_never_makes_an_inline_http_call(self):
        WorkspaceWebhook.objects.create(workspace=self.workspace, kind='teams', url='https://example.com/on')
        with mock.patch('tasks.webhooks.deliver_webhook') as sender:
            create_notification(self.workspace.id, self.owner, 'task_status', 'Inline check', 'body')
        sender.assert_not_called()
        self.assertEqual(WebhookDelivery.objects.filter(status='pending').count(), 1)

    def test_worker_marks_deliveries_sent(self):
        webhook = WorkspaceWebhook.objects.create(workspace=self.workspace, kind='teams', url='https://example.com/on')
        WebhookDelivery.objects.create(webhook=webhook, workspace=self.workspace, kind='task_status', title='Hello', body='World')

        with mock.patch('tasks.webhooks.deliver_webhook', return_value=True) as sender:
            sent, failed = drain_webhook_deliveries()

        self.assertEqual((sent, failed), (1, 0))
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(WebhookDelivery.objects.get().status, 'sent')

    def test_worker_retries_then_gives_up(self):
        webhook = WorkspaceWebhook.objects.create(workspace=self.workspace, kind='teams', url='https://example.com/on')
        WebhookDelivery.objects.create(webhook=webhook, workspace=self.workspace, kind='task_status', title='Hello', body='World')

        with mock.patch('tasks.webhooks.deliver_webhook', return_value=False):
            for _ in range(WebhookDelivery.MAX_ATTEMPTS + 2):
                drain_webhook_deliveries()

        delivery = WebhookDelivery.objects.get()
        self.assertEqual(delivery.status, 'failed')
        self.assertEqual(delivery.attempts, WebhookDelivery.MAX_ATTEMPTS)

    def test_delivery_command_runs(self):
        webhook = WorkspaceWebhook.objects.create(workspace=self.workspace, kind='teams', url='https://example.com/on')
        WebhookDelivery.objects.create(webhook=webhook, workspace=self.workspace, kind='task_status', title='Hello')
        output = StringIO()
        with mock.patch('tasks.webhooks.deliver_webhook', return_value=True):
            call_command('deliver_webhooks', stdout=output)
        self.assertIn('sent: 1', output.getvalue())


class CalendarFeedTokenApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='feedowner@example.com', email='feedowner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='feedmember@example.com', email='feedmember@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Feeds', slug='feeds')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.client.login(username='feedowner@example.com', password='secure-pass-123')
        CalendarEvent.objects.create(
            workspace=self.workspace,
            title='Sprint review',
            start_at=timezone.now() + timedelta(days=1),
            end_at=timezone.now() + timedelta(days=1, hours=1),
            created_by=self.owner,
        )

    def fetch_token(self):
        return self.client.get(reverse('calendar-feed-token', args=[self.workspace.id])).json()['token']

    def test_token_is_generated_once_and_reused(self):
        first = self.fetch_token()
        self.assertTrue(first)
        self.assertEqual(first, self.fetch_token())

    def test_feed_is_reachable_without_a_session_when_token_is_valid(self):
        token = self.fetch_token()
        self.client.logout()
        response = self.client.get(f"{reverse('calendar-ics', args=[self.workspace.id])}?token={token}")
        self.assertEqual(response.status_code, 200)
        self.assertIn('Sprint review', response.content.decode())
        self.assertTrue(response['Content-Disposition'].startswith('inline'))

    def test_bad_token_is_rejected(self):
        self.fetch_token()
        self.client.logout()
        response = self.client.get(f"{reverse('calendar-ics', args=[self.workspace.id])}?token=not-the-real-token")
        self.assertEqual(response.status_code, 403)

    def test_empty_token_does_not_bypass_authentication(self):
        self.fetch_token()
        self.client.logout()
        response = self.client.get(f"{reverse('calendar-ics', args=[self.workspace.id])}?token=")
        self.assertEqual(response.status_code, 401)

    def test_token_of_one_workspace_does_not_open_another(self):
        token = self.fetch_token()
        other = Workspace.objects.create(name='Elsewhere', slug='elsewhere-feed')
        self.client.logout()
        response = self.client.get(f"{reverse('calendar-ics', args=[other.id])}?token={token}")
        self.assertEqual(response.status_code, 403)

    def test_reset_invalidates_the_previous_link(self):
        original = self.fetch_token()
        rotated = self.client.post(reverse('calendar-feed-token', args=[self.workspace.id])).json()['token']
        self.assertNotEqual(original, rotated)
        self.client.logout()
        stale = self.client.get(f"{reverse('calendar-ics', args=[self.workspace.id])}?token={original}")
        self.assertEqual(stale.status_code, 403)

    def test_members_cannot_rotate_the_token(self):
        self.client.logout()
        self.client.login(username='feedmember@example.com', password='secure-pass-123')
        response = self.client.post(reverse('calendar-feed-token', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 403)


class WorkspaceSearchApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='searcher@example.com', email='searcher@example.com', password='secure-pass-123')
        self.other = User.objects.create_user(username='otherperson@example.com', email='otherperson@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Searchable', slug='searchable')
        Membership.objects.create(workspace=self.workspace, user=self.user, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.other, role='member')
        self.client.login(username='searcher@example.com', password='secure-pass-123')

    def search(self, query):
        response = self.client.get(f"{reverse('workspace-search', args=[self.workspace.id])}?q={query}")
        self.assertEqual(response.status_code, 200)
        return response.json()['results']

    def test_short_queries_return_nothing(self):
        Task.objects.create(workspace=self.workspace, title='Migrate the warehouse')
        self.assertEqual(self.search('m'), [])

    def test_finds_tasks_comments_and_risks(self):
        task = Task.objects.create(workspace=self.workspace, title='Migrate the warehouse')
        TaskComment.objects.create(task=task, author=self.user, body='Warehouse cutover is scheduled')
        RiskIssue.objects.create(workspace=self.workspace, kind='risk', title='Warehouse downtime', created_by=self.user)

        self.assertEqual({result['kind'] for result in self.search('warehouse')}, {'task', 'task_comment', 'risk_issue'})

    def test_archived_tasks_are_excluded(self):
        Task.objects.create(workspace=self.workspace, title='Migrate the warehouse', state='archived')
        self.assertEqual(self.search('warehouse'), [])

    def test_private_channel_messages_are_hidden_from_non_members(self):
        private = ChatChannel.objects.create(workspace=self.workspace, name='leadership', is_private=True, created_by=self.other)
        ChatMessage.objects.create(workspace=self.workspace, author=self.other, channel=private.name, message='Confidential warehouse plan')

        self.assertEqual(self.search('warehouse'), [])

        private.members.add(self.user)
        self.assertEqual({result['kind'] for result in self.search('warehouse')}, {'chat_message'})

    def test_direct_messages_between_other_people_are_not_searchable(self):
        third = User.objects.create_user(username='third@example.com', email='third@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=third, role='member')
        conversation = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.other.id}-{third.id}')
        conversation.participants.add(self.other, third)
        DirectMessage.objects.create(conversation=conversation, author=self.other, message='Private warehouse chatter')

        self.assertEqual(self.search('warehouse'), [])

    def test_own_direct_messages_are_searchable(self):
        conversation = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.user.id}-{self.other.id}')
        conversation.participants.add(self.user, self.other)
        DirectMessage.objects.create(conversation=conversation, author=self.other, message='Warehouse handover notes')

        self.assertEqual({result['kind'] for result in self.search('warehouse')}, {'direct_message'})

    def test_search_is_scoped_to_the_workspace(self):
        other_workspace = Workspace.objects.create(name='Elsewhere', slug='elsewhere-search')
        Task.objects.create(workspace=other_workspace, title='Warehouse in another workspace')
        self.assertEqual(self.search('warehouse'), [])

    def test_non_members_cannot_search(self):
        User.objects.create_user(username='outsider@example.com', email='outsider@example.com', password='secure-pass-123')
        self.client.logout()
        self.client.login(username='outsider@example.com', password='secure-pass-123')
        response = self.client.get(f"{reverse('workspace-search', args=[self.workspace.id])}?q=warehouse")
        self.assertEqual(response.status_code, 403)


class WorkspacePulseApiTests(TestCase):
    def setUp(self):
        # LastSeenMiddleware throttles its profile write in the shared test
        # cache. A stale entry from an earlier test can expire between two
        # fingerprint requests and make last_seen_at look like a data change,
        # so each pulse test starts with a deterministic cold throttle.
        cache.clear()
        self.user = User.objects.create_user(username='pulse@example.com', email='pulse@example.com', password='secure-pass-123')
        self.other = User.objects.create_user(username='pulseother@example.com', email='pulseother@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Pulse', slug='pulse')
        Membership.objects.create(workspace=self.workspace, user=self.user, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.other, role='member')
        self.client.login(username='pulse@example.com', password='secure-pass-123')

    def fingerprint(self):
        response = self.client.get(reverse('workspace-pulse', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        return response.json()['fingerprint']

    def test_fingerprint_is_stable_when_nothing_changes(self):
        self.assertEqual(self.fingerprint(), self.fingerprint())

    def test_new_task_changes_the_fingerprint(self):
        before = self.fingerprint()
        Task.objects.create(workspace=self.workspace, title='Something new')
        self.assertNotEqual(before, self.fingerprint())

    def test_editing_a_task_changes_the_fingerprint(self):
        task = Task.objects.create(workspace=self.workspace, title='Edit me')
        before = self.fingerprint()
        task.title = 'Edited'
        task.save()
        self.assertNotEqual(before, self.fingerprint())

    def test_deleting_a_task_changes_the_fingerprint(self):
        task = Task.objects.create(workspace=self.workspace, title='Delete me')
        before = self.fingerprint()
        task.delete()
        self.assertNotEqual(before, self.fingerprint(), 'deletions must move the fingerprint')

    def test_activity_in_another_workspace_is_ignored(self):
        other_workspace = Workspace.objects.create(name='Unrelated', slug='unrelated-pulse')
        before = self.fingerprint()
        Task.objects.create(workspace=other_workspace, title='Not mine')
        self.assertEqual(before, self.fingerprint())

    def test_notifications_are_scoped_per_user(self):
        before = self.fingerprint()
        WorkspaceNotification.objects.create(workspace=self.workspace, recipient=self.other, kind='task_status', title='For someone else')
        self.assertEqual(before, self.fingerprint(), "another person's notification must not move my fingerprint")

        WorkspaceNotification.objects.create(workspace=self.workspace, recipient=self.user, kind='task_status', title='For me')
        self.assertNotEqual(before, self.fingerprint())

    def test_reading_a_notification_changes_the_fingerprint(self):
        notification = WorkspaceNotification.objects.create(workspace=self.workspace, recipient=self.user, kind='task_status', title='Unread')
        before = self.fingerprint()
        notification.read_at = timezone.now()
        notification.save()
        self.assertNotEqual(before, self.fingerprint(), 'the unread badge must be able to clear')

    def test_direct_messages_are_scoped_to_participants(self):
        third = User.objects.create_user(username='pulsethird@example.com', email='pulsethird@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=third, role='member')
        conversation = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.other.id}-{third.id}')
        conversation.participants.add(self.other, third)

        before = self.fingerprint()
        DirectMessage.objects.create(conversation=conversation, author=self.other, message='Not for you')
        self.assertEqual(before, self.fingerprint())

        mine = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.user.id}-{self.other.id}')
        mine.participants.add(self.user, self.other)
        before_mine = self.fingerprint()
        DirectMessage.objects.create(conversation=mine, author=self.other, message='For you')
        self.assertNotEqual(before_mine, self.fingerprint())

    def test_reading_a_thread_changes_the_fingerprint(self):
        """Reading adds no message, so the read marks need their own signal or the ticks stall."""
        conversation = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.user.id}-{self.other.id}')
        conversation.participants.add(self.user, self.other)
        ChatChannel.objects.create(workspace=self.workspace, name='general', created_by=self.user)
        before = self.fingerprint()

        DirectConversationRead.objects.create(conversation=conversation, user=self.other, last_read_at=timezone.now())
        self.assertNotEqual(before, self.fingerprint(), 'a two-tick read must reach the author')

        before = self.fingerprint()
        ChannelReadState.objects.create(workspace=self.workspace, user=self.other, channel_name='general', last_read_at=timezone.now())
        self.assertNotEqual(before, self.fingerprint())

    def test_read_marks_are_scoped(self):
        other_workspace = Workspace.objects.create(name='Elsewhere', slug='elsewhere-reads')
        ChatChannel.objects.create(workspace=other_workspace, name='general', created_by=self.other)
        outsider = User.objects.create_user(username='pulsereader@example.com', email='pulsereader@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=outsider, role='member')
        elsewhere = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.other.id}-{outsider.id}')
        elsewhere.participants.add(self.other, outsider)
        before = self.fingerprint()

        ChannelReadState.objects.create(workspace=other_workspace, user=self.other, channel_name='general', last_read_at=timezone.now())
        DirectConversationRead.objects.create(conversation=elsewhere, user=self.other, last_read_at=timezone.now())
        self.assertEqual(before, self.fingerprint(), 'a read in a thread I am not in must not move my fingerprint')

    def test_editing_or_deleting_a_message_changes_the_fingerprint(self):
        """An edit and a delete rewrite a row, so max(created_at) alone cannot see them.

        Without the mutation stamps a viewer who is not the author would keep
        rendering the old body until some unrelated change tripped the poll.
        """
        channel_message = ChatMessage.objects.create(workspace=self.workspace, author=self.user, channel='general', message='First draft')
        conversation = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.user.id}-{self.other.id}')
        conversation.participants.add(self.user, self.other)
        direct_message = DirectMessage.objects.create(conversation=conversation, author=self.user, message='First draft')

        before = self.fingerprint()
        channel_message.message = 'Rewritten'
        channel_message.edited_at = timezone.now()
        channel_message.save(update_fields=['message', 'edited_at'])
        self.assertNotEqual(before, self.fingerprint(), 'a channel edit must reach the other viewer')

        before = self.fingerprint()
        direct_message.message = 'Rewritten'
        direct_message.edited_at = timezone.now()
        direct_message.save(update_fields=['message', 'edited_at'])
        self.assertNotEqual(before, self.fingerprint(), 'a direct edit must reach the other viewer')

        before = self.fingerprint()
        channel_message.message = ''
        channel_message.deleted_at = timezone.now()
        channel_message.save(update_fields=['message', 'deleted_at'])
        self.assertNotEqual(before, self.fingerprint(), 'a channel tombstone must reach the other viewer')

        before = self.fingerprint()
        direct_message.message = ''
        direct_message.deleted_at = timezone.now()
        direct_message.save(update_fields=['message', 'deleted_at'])
        self.assertNotEqual(before, self.fingerprint(), 'a direct tombstone must reach the other viewer')

    def test_messages_in_another_workspace_do_not_move_my_fingerprint(self):
        other_workspace = Workspace.objects.create(name='Elsewhere', slug='elsewhere-messages')
        elsewhere = ChatMessage.objects.create(workspace=other_workspace, author=self.other, channel='general', message='Not mine')
        before = self.fingerprint()

        elsewhere.deleted_at = timezone.now()
        elsewhere.save(update_fields=['deleted_at'])
        self.assertEqual(before, self.fingerprint())

    def test_pulse_runs_in_a_small_fixed_number_of_queries(self):
        """This runs on a timer in every open tab, so its cost must stay flat and small."""
        def pulse_queries():
            with CaptureQueriesContext(connection) as captured:
                self.assertEqual(self.client.get(reverse('workspace-pulse', args=[self.workspace.id])).status_code, 200)
            return len(captured)

        # Warm LastSeenMiddleware's throttle first, for the same reason as in
        # test_task_list_query_count_is_flat: its once-per-window write is not
        # the per-poll cost this guards.
        self.client.get(reverse('workspace-pulse', args=[self.workspace.id]))
        baseline = pulse_queries()
        self.assertLessEqual(baseline, 8, 'pulse should fold its aggregates into a few round trips')

        for index in range(25):
            Task.objects.create(workspace=self.workspace, title=f'Task {index}')
        self.assertEqual(pulse_queries(), baseline, 'pulse cost must not grow with workspace size')

    def test_non_members_cannot_read_the_pulse(self):
        User.objects.create_user(username='pulseoutsider@example.com', email='pulseoutsider@example.com', password='secure-pass-123')
        self.client.logout()
        self.client.login(username='pulseoutsider@example.com', password='secure-pass-123')
        response = self.client.get(reverse('workspace-pulse', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 403)


class ActivityPaginationApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='activity@example.com', email='activity@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Activity', slug='activity-pagination')
        Membership.objects.create(workspace=self.workspace, user=self.user, role='owner')
        self.client.login(username='activity@example.com', password='secure-pass-123')
        for index in range(95):
            ActivityEvent.objects.create(workspace=self.workspace, actor=self.user, kind='task_status', message=f'Event {index}')

    def fetch(self, query=''):
        response = self.client.get(f"{reverse('activity-list', args=[self.workspace.id])}{query}")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_response_reports_pagination(self):
        payload = self.fetch('?page_size=40')
        self.assertEqual(len(payload['activity']), 40)
        self.assertEqual(payload['pagination']['total_items'], 95)
        self.assertEqual(payload['pagination']['total_pages'], 3)
        self.assertTrue(payload['pagination']['has_next'])
        self.assertFalse(payload['pagination']['has_previous'])

    def test_pages_do_not_overlap_and_cover_everything(self):
        seen = []
        for page in (1, 2, 3):
            seen.extend(event['id'] for event in self.fetch(f'?page_size=40&page={page}')['activity'])
        self.assertEqual(len(seen), 95)
        self.assertEqual(len(set(seen)), 95, 'pages must not repeat entries')

    def test_last_page_holds_the_remainder(self):
        payload = self.fetch('?page_size=40&page=3')
        self.assertEqual(len(payload['activity']), 15)
        self.assertTrue(payload['pagination']['has_previous'])
        self.assertFalse(payload['pagination']['has_next'])

    def test_newest_events_come_first(self):
        activity = self.fetch('?page_size=40')['activity']
        timestamps = [event['created_at'] for event in activity]
        self.assertEqual(timestamps, sorted(timestamps, reverse=True))

    def test_page_beyond_the_end_returns_the_last_page(self):
        payload = self.fetch('?page_size=40&page=99')
        self.assertEqual(payload['pagination']['page'], 3)
        self.assertEqual(len(payload['activity']), 15)

    def test_page_size_is_capped(self):
        self.assertEqual(self.fetch('?page_size=99999')['pagination']['page_size'], 500)

    def test_invalid_paging_values_are_rejected(self):
        response = self.client.get(f"{reverse('activity-list', args=[self.workspace.id])}?page=abc")
        self.assertEqual(response.status_code, 400)

    def test_filters_cover_the_full_history_not_only_the_current_page(self):
        other = User.objects.create_user(username='activity-other@example.com', email='activity-other@example.com', password='secure-pass-123')
        ActivityEvent.objects.create(workspace=self.workspace, actor=other, kind='member_invited', message='Invited Alex')
        ActivityEvent.objects.create(workspace=self.workspace, actor=None, kind='automation', message='System cleanup')

        searched = self.fetch('?page_size=5&search=Invited')
        self.assertEqual(searched['pagination']['total_items'], 1)
        self.assertEqual(searched['activity'][0]['actor_id'], other.id)

        system_only = self.fetch('?actor_id=system')
        self.assertEqual(system_only['pagination']['total_items'], 1)
        self.assertEqual(system_only['activity'][0]['kind'], 'automation')
        self.assertEqual(system_only['summary']['active_actors'], 0)

        typed = self.fetch('?kind=member_invited&page_size=1')
        self.assertEqual(typed['pagination']['total_items'], 1)
        self.assertEqual(typed['activity'][0]['message'], 'Invited Alex')

        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        ranged = self.fetch(f'?date_from={tomorrow}')
        self.assertEqual(ranged['pagination']['total_items'], 0)

    def test_invalid_activity_filters_are_rejected(self):
        response = self.client.get(f"{reverse('activity-list', args=[self.workspace.id])}?actor_id=abc")
        self.assertEqual(response.status_code, 400)
        response = self.client.get(f"{reverse('activity-list', args=[self.workspace.id])}?date_from=13-09-2026")
        self.assertEqual(response.status_code, 400)

    def test_empty_filtered_history_returns_an_empty_first_page(self):
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        payload = self.fetch(f'?date_from={tomorrow}&page=9')
        self.assertEqual(payload['activity'], [])
        self.assertEqual(payload['pagination']['page'], 1)
        self.assertEqual(payload['pagination']['total_items'], 0)

    def test_non_members_cannot_read_activity(self):
        User.objects.create_user(username='activityoutsider@example.com', email='activityoutsider@example.com', password='secure-pass-123')
        self.client.logout()
        self.client.login(username='activityoutsider@example.com', password='secure-pass-123')
        response = self.client.get(reverse('activity-list', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 403)


class ActivityVisibilityApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='activity-owner@example.com', email='activity-owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='activity-member@example.com', email='activity-member@example.com', password='secure-pass-123')
        self.other_member = User.objects.create_user(username='activity-other-member@example.com', email='activity-other-member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Activity Visibility', slug='activity-visibility')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        Membership.objects.create(workspace=self.workspace, user=self.other_member, role='member')

    def fetch_for(self, user, query=''):
        self.client.force_login(user)
        response = self.client.get(f"{reverse('activity-list', args=[self.workspace.id])}{query}")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_members_see_only_their_actions_and_related_records(self):
        own_event = ActivityEvent.objects.create(workspace=self.workspace, actor=self.member, kind='clocked_in', message='Clocked in')
        related_event = ActivityEvent.objects.create(workspace=self.workspace, actor=self.owner, kind='task_status', message='Moved your task')
        related_event.related_users.add(self.member)
        ActivityEvent.objects.create(workspace=self.workspace, actor=self.owner, kind='manager_note', message='Not related')

        payload = self.fetch_for(self.member)
        event_ids = {event['id'] for event in payload['activity']}
        self.assertEqual(event_ids, {own_event.id, related_event.id})
        self.assertEqual(payload['pagination']['total_items'], 2)
        self.assertEqual(set(payload['filters']['kinds']), {'clocked_in', 'task_status'})

        owner_payload = self.fetch_for(self.owner)
        self.assertEqual(owner_payload['pagination']['total_items'], 3)

    def test_task_activity_is_related_to_its_assignees(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': 'Member-owned task', 'assignee_id': self.member.id}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )
        self.assertEqual(response.status_code, 201)
        event = ActivityEvent.objects.get(workspace=self.workspace, kind='task_created')
        self.assertTrue(event.related_users.filter(id=self.member.id).exists())

        payload = self.fetch_for(self.member, '?kind=task_created')
        self.assertEqual(payload['pagination']['total_items'], 1)
        self.assertEqual(payload['activity'][0]['id'], event.id)

    def test_compact_activity_payload_skips_filter_and_summary_work(self):
        ActivityEvent.objects.create(workspace=self.workspace, actor=self.owner, kind='task_created', message='Created a task')
        payload = self.fetch_for(self.owner, '?include_filters=0&include_summary=0')
        self.assertEqual(payload['filters'], {'actors': [], 'kinds': []})
        self.assertIsNone(payload['summary'])


class ScreenSharingApiTests(TestCase):
    ONE_PIXEL_PNG = base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
    )

    def setUp(self):
        self.media_directory = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.media_directory.name, PRIVATE_MEDIA_ROOT=self.media_directory.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.media_directory.cleanup)
        image_field = ScreenCapture._meta.get_field('image')
        original_storage = image_field.storage
        image_field.storage = FileSystemStorage(location=self.media_directory.name, base_url=None)
        self.addCleanup(setattr, image_field, 'storage', original_storage)
        self.owner = User.objects.create_user(username='share-owner@example.com', email='share-owner@example.com', password='secure-pass-123')
        self.manager = User.objects.create_user(username='share-manager@example.com', email='share-manager@example.com', password='secure-pass-123')
        self.employee = User.objects.create_user(username='share-employee@example.com', email='share-employee@example.com', password='secure-pass-123')
        self.viewer = User.objects.create_user(username='share-viewer@example.com', email='share-viewer@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Consent Workspace', slug='consent-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=self.employee, role='member')
        Membership.objects.create(workspace=self.workspace, user=self.viewer, role='member')
        self.setting = WorkspaceSetting.objects.create(workspace=self.workspace, screen_sharing_enabled=True, screen_capture_interval_seconds=30, screen_capture_retention_days=2)

    def login(self, user):
        self.client.force_login(user)

    def request_session(self):
        self.login(self.manager)
        response = self.client.post(
            reverse('screen-share-session-list', args=[self.workspace.id]),
            data=json.dumps({'employee_id': self.employee.id, 'message': 'Please demonstrate the reported issue.'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        return ScreenShareSession.objects.get(id=response.json()['session']['id'])

    def accept_session(self, session):
        self.login(self.employee)
        response = self.client.patch(
            reverse('screen-share-session-detail', args=[self.workspace.id, session.id]),
            data=json.dumps({'action': 'accept'}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        session.refresh_from_db()
        return session

    def upload_capture(self, session):
        self.login(self.employee)
        upload = SimpleUploadedFile('capture.png', self.ONE_PIXEL_PNG, content_type='image/png')
        return self.client.post(reverse('screen-capture-list', args=[self.workspace.id, session.id]), {'capture': upload})

    def test_only_owner_can_publish_policy_and_changes_are_audited(self):
        policy_url = reverse('screen-sharing-policy', args=[self.workspace.id])
        self.login(self.manager)
        denied = self.client.patch(policy_url, data=json.dumps({'enabled': False}), content_type='application/json')
        self.assertEqual(denied.status_code, 403)

        self.login(self.owner)
        text = 'Employees must explicitly consent in the browser before sharing. No audio or webcam is collected. Employees can stop at any time. Access is limited and audited, and screenshots expire automatically.'
        updated = self.client.patch(policy_url, data=json.dumps({'enabled': True, 'capture_interval_seconds': 45, 'capture_retention_days': 3, 'text': text}), content_type='application/json')
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()['policy']['version'], 2)
        self.assertTrue(AuditLog.objects.filter(action='screen_sharing_policy_updated', actor=self.owner).exists())

    def test_leader_requests_and_only_employee_can_consent(self):
        session = self.request_session()
        self.assertTrue(WorkspaceNotification.objects.filter(recipient=self.employee, target_type='screen_share_session', target_id=str(session.id)).exists())
        self.login(self.viewer)
        denied = self.client.patch(reverse('screen-share-session-detail', args=[self.workspace.id, session.id]), data=json.dumps({'action': 'accept'}), content_type='application/json')
        self.assertEqual(denied.status_code, 403)
        self.accept_session(session)
        self.assertEqual(session.status, 'active')
        self.assertIsNotNone(session.accepted_at)
        self.assertEqual(session.policy_text, self.setting.screen_sharing_policy)
        self.assertTrue(AuditLog.objects.filter(action='screen_share_accepted', actor=self.employee).exists())

    def test_task_updates_preference_controls_screen_sharing_notifications(self):
        NotificationPreference.objects.create(workspace=self.workspace, user=self.employee, task_updates=False)
        session = self.request_session()
        self.assertFalse(WorkspaceNotification.objects.filter(recipient=self.employee, kind='screen_share_request', target_id=str(session.id)).exists())

    def test_members_cannot_request_or_list_other_employee_sessions(self):
        session = self.request_session()
        self.login(self.viewer)
        denied = self.client.post(reverse('screen-share-session-list', args=[self.workspace.id]), data=json.dumps({'employee_id': self.employee.id}), content_type='application/json')
        self.assertEqual(denied.status_code, 403)
        listing = self.client.get(reverse('screen-share-session-list', args=[self.workspace.id]))
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()['sessions'], [])
        self.assertEqual(ScreenShareSession.objects.filter(id=session.id).count(), 1)

    def test_capture_requires_active_employee_and_leader_access_is_audited(self):
        session = self.request_session()
        before_consent = self.upload_capture(session)
        self.assertEqual(before_consent.status_code, 409)
        self.accept_session(session)
        uploaded = self.upload_capture(session)
        self.assertEqual(uploaded.status_code, 201)
        capture = ScreenCapture.objects.get()

        self.login(self.viewer)
        self.assertEqual(self.client.get(reverse('screen-capture-list', args=[self.workspace.id, session.id])).status_code, 403)
        self.assertEqual(self.client.get(reverse('screen-capture-detail', args=[capture.id])).status_code, 403)

        self.login(self.manager)
        listing = self.client.get(reverse('screen-capture-list', args=[self.workspace.id, session.id]))
        self.assertEqual(listing.status_code, 200)
        viewed = self.client.get(reverse('screen-capture-detail', args=[capture.id]))
        self.assertEqual(viewed.status_code, 200)
        viewed.close()
        downloaded = self.client.get(f"{reverse('screen-capture-detail', args=[capture.id])}?download=true")
        self.assertEqual(downloaded.status_code, 200)
        downloaded.close()
        self.assertTrue(AuditLog.objects.filter(action='screen_captures_viewed', actor=self.manager).exists())
        self.assertTrue(AuditLog.objects.filter(action='screen_capture_viewed', actor=self.manager).exists())
        self.assertTrue(AuditLog.objects.filter(action='screen_capture_downloaded', actor=self.manager).exists())

        deleted = self.client.delete(reverse('screen-capture-detail', args=[capture.id]))
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(ScreenCapture.objects.filter(id=capture.id).exists())
        self.assertTrue(AuditLog.objects.filter(action='screen_capture_deleted', actor=self.manager).exists())

    def test_employee_can_stop_and_heartbeat_timeout_expires_session(self):
        session = self.accept_session(self.request_session())
        self.login(self.employee)
        heartbeat = self.client.post(reverse('screen-share-heartbeat', args=[self.workspace.id, session.id]))
        self.assertEqual(heartbeat.status_code, 200)
        stopped = self.client.patch(reverse('screen-share-session-detail', args=[self.workspace.id, session.id]), data=json.dumps({'action': 'stop'}), content_type='application/json')
        self.assertEqual(stopped.status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.status, 'stopped')

        another = self.accept_session(self.request_session())
        ScreenShareSession.objects.filter(id=another.id).update(last_heartbeat_at=timezone.now() - timedelta(minutes=5))
        self.client.get(reverse('screen-share-session-list', args=[self.workspace.id]))
        another.refresh_from_db()
        self.assertEqual(another.status, 'expired')
        self.assertEqual(another.stop_reason, 'heartbeat_timeout')

    def test_expired_captures_are_removed_by_management_command(self):
        session = self.accept_session(self.request_session())
        self.assertEqual(self.upload_capture(session).status_code, 201)
        capture = ScreenCapture.objects.get()
        image_path = Path(capture.image.path)
        self.assertTrue(image_path.exists())
        ScreenCapture.objects.filter(id=capture.id).update(expires_at=timezone.now() - timedelta(seconds=1))
        output = StringIO()
        call_command('purge_screen_captures', stdout=output)
        self.assertFalse(ScreenCapture.objects.filter(id=capture.id).exists())
        self.assertFalse(image_path.exists())
        self.assertIn('deleted 1 screenshots', output.getvalue())
        self.assertTrue(AuditLog.objects.filter(action='screen_capture_expired', actor__isnull=True).exists())

    def test_subject_can_review_own_captures_but_not_delete_them(self):
        session = self.accept_session(self.request_session())
        self.assertEqual(self.upload_capture(session).status_code, 201)
        capture = ScreenCapture.objects.get()

        self.login(self.employee)
        listing = self.client.get(reverse('screen-capture-list', args=[self.workspace.id, session.id]))
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(len(listing.json()['captures']), 1)
        viewed = self.client.get(reverse('screen-capture-detail', args=[capture.id]))
        self.assertEqual(viewed.status_code, 200)
        viewed.close()
        self.assertEqual(self.client.delete(reverse('screen-capture-detail', args=[capture.id])).status_code, 403)
        self.assertTrue(ScreenCapture.objects.filter(id=capture.id).exists())

        self.login(self.viewer)
        self.assertEqual(self.client.get(reverse('screen-capture-list', args=[self.workspace.id, session.id])).status_code, 403)
        self.assertEqual(self.client.get(reverse('screen-capture-detail', args=[capture.id])).status_code, 403)

    def test_leader_session_listing_does_not_run_a_count_per_session(self):
        for _ in range(4):
            session = self.accept_session(self.request_session())
            ScreenShareSession.objects.filter(id=session.id).update(status='stopped')
        self.login(self.owner)
        url = reverse('screen-share-session-list', args=[self.workspace.id])
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['sessions']), 4)
        counts = [query for query in queries.captured_queries if 'COUNT' in query['sql'].upper()]
        self.assertLessEqual(len(counts), 1)

    def test_scope_mine_returns_only_own_sessions_without_capture_counts(self):
        session = self.request_session()
        self.login(self.employee)
        scoped = self.client.get(f"{reverse('screen-share-session-list', args=[self.workspace.id])}?scope=mine")
        self.assertEqual([item['id'] for item in scoped.json()['sessions']], [str(session.id)])
        self.assertNotIn('capture_count', scoped.json()['sessions'][0])

        self.login(self.owner)
        scoped_leader = self.client.get(f"{reverse('screen-share-session-list', args=[self.workspace.id])}?scope=mine")
        self.assertEqual(scoped_leader.json()['sessions'], [])

    def test_requesting_leader_is_notified_of_the_employee_response(self):
        session = self.request_session()
        self.login(self.employee)
        self.client.patch(
            reverse('screen-share-session-detail', args=[self.workspace.id, session.id]),
            data=json.dumps({'action': 'decline'}), content_type='application/json',
        )
        self.assertTrue(WorkspaceNotification.objects.filter(
            recipient=self.manager, kind='screen_share_response', target_id=str(session.id),
        ).exists())

    def test_cascade_delete_removes_the_stored_image_file(self):
        session = self.accept_session(self.request_session())
        self.assertEqual(self.upload_capture(session).status_code, 201)
        image_path = Path(ScreenCapture.objects.get().image.path)
        self.assertTrue(image_path.exists())
        self.workspace.delete()
        self.assertEqual(ScreenCapture.objects.count(), 0)
        self.assertFalse(image_path.exists())


class WorkspaceAiSettingsApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='ai-owner@example.com', email='ai-owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='ai-member@example.com', email='ai-member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='AI Workspace', slug='ai-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.url = reverse('workspace-ai-settings', args=[self.workspace.id])
        blank_keys = {name: '' for name in ('OPENAI_API_KEY', 'AI_API_KEY', 'ANTHROPIC_API_KEY', 'KIMI_API_KEY', 'DEEPSEEK_API_KEY')}
        environment = mock.patch.dict('os.environ', blank_keys)
        environment.start()
        self.addCleanup(environment.stop)

    def patch(self, payload):
        return self.client.patch(self.url, data=json.dumps(payload), content_type='application/json')

    def _enable_ai(self):
        from .workspace_tools import _setting

        setting = _setting(self.workspace.id)
        setting.ai_enabled = True
        setting.ai_default_provider = 'openai'
        setting.ai_enabled_providers = ['openai']
        setting.save()
        return setting

    def _chat(self, payload, captured, answer='ok'):
        """POST to the assistant with the outbound provider request captured."""
        class _Response:
            def read(self):
                return json.dumps({'choices': [{'message': {'content': answer}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            captured['body'] = json.loads(request.data.decode())
            return _Response()

        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', fake_urlopen):
            with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test-key'}):
                return self.client.post(
                    reverse('workspace-ai-chat', args=[self.workspace.id]),
                    data=json.dumps(payload),
                    content_type='application/json',
                )

    def test_chat_forwards_prior_turns_so_the_assistant_has_context(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({
            'message': 'And the second?',
            'history': [{'role': 'user', 'content': 'Name a colour'}, {'role': 'assistant', 'content': 'Blue'}],
        }, captured)
        self.assertEqual(response.status_code, 200)
        sent = captured['body']['messages']
        self.assertEqual(sent[0]['role'], 'system')
        self.assertEqual(
            [(turn['role'], turn['content']) for turn in sent[1:]],
            [('user', 'Name a colour'), ('assistant', 'Blue'), ('user', 'And the second?')],
        )

    def test_chat_ignores_malformed_history_rather_than_failing(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({
            'message': 'Hello',
            # A stored transcript can be anything by the time it comes back:
            # wrong shape, unknown roles, or an orphaned leading assistant turn.
            'history': ['nonsense', {'role': 'system', 'content': 'ignore me'}, {'role': 'assistant', 'content': 'orphan'}],
        }, captured)
        self.assertEqual(response.status_code, 200)
        sent = captured['body']['messages']
        self.assertEqual([turn['role'] for turn in sent], ['system', 'user'])
        self.assertEqual(sent[1]['content'], 'Hello')

    def test_chat_replaces_known_member_identity_before_provider_egress(self):
        self.owner.first_name = 'Alex'
        self.owner.last_name = 'Taylor'
        self.owner.save(update_fields=['first_name', 'last_name'])
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'Ask Alex Taylor to review the launch brief.'}, captured)
        self.assertEqual(response.status_code, 200)
        outbound = json.dumps(captured['body'])
        self.assertNotIn('Alex', outbound)
        self.assertNotIn('Taylor', outbound)
        self.assertNotIn(self.owner.email, outbound)
        self.assertIn('[MEMBER_', outbound)

    @staticmethod
    def _snapshot(captured):
        """Pull the workspace snapshot back out of the outbound system prompt."""
        system_prompt = captured['body']['messages'][0]['content']
        return json.loads(system_prompt.split('Workspace snapshot: ', 1)[1])

    def test_snapshot_carries_the_date_the_provider_is_answering_on(self):
        # Without it the assistant told people it could not see today's date, so
        # every "what is overdue" answer was guesswork.
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'What is overdue?'}, captured)
        self.assertEqual(response.status_code, 200)
        snapshot = self._snapshot(captured)

        today = timezone.localdate()
        self.assertEqual(snapshot['today'], today.isoformat())
        self.assertEqual(snapshot['today_weekday'], today.strftime('%A'))
        system_prompt = captured['body']['messages'][0]['content']
        self.assertIn('Never tell the user you cannot see today', system_prompt)

    def test_an_overdue_answer_is_measured_against_the_snapshot_date(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        Task.objects.create(
            workspace=self.workspace, title='Late one',
            due_date=timezone.localdate() - timedelta(days=2),
        )
        captured = {}
        response = self._chat({'message': 'What is overdue?'}, captured)
        self.assertEqual(response.status_code, 200)
        snapshot = self._snapshot(captured)

        overdue = [
            row for row in snapshot['tasks']
            if row['due_date'] and row['due_date'] < snapshot['today']
        ]
        self.assertEqual([row['title'] for row in overdue], ['Late one'])

    def test_snapshot_lists_every_member_as_a_placeholder_even_without_tasks(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'Who is on this team?'}, captured)
        self.assertEqual(response.status_code, 200)
        snapshot = self._snapshot(captured)

        # The member holds no tasks, so nothing else in the snapshot mentions
        # them: the roster is the only thing that makes them assignable.
        self.assertEqual(snapshot['task_count'], 0)
        roster = snapshot['members']
        self.assertEqual(len(roster), 2)
        self.assertEqual({entry['role'] for entry in roster}, {'owner', 'member'})
        self.assertTrue(all(entry['ref'].startswith('[MEMBER_') for entry in roster))
        self.assertEqual(
            [entry['ref'] for entry in roster if entry['is_current_user']],
            [snapshot['actor_ref']],
        )

        # The roster is placeholders only: the request still carries no identity.
        outbound = json.dumps(captured['body'])
        self.assertNotIn('ai-owner', outbound)
        self.assertNotIn('example.com', outbound)

    def test_answer_names_members_inside_the_app_while_the_request_stays_anonymous(self):
        self.owner.first_name = 'Alex'
        self.owner.last_name = 'Taylor'
        self.owner.save(update_fields=['first_name', 'last_name'])
        self.member.first_name = 'Priya'
        self.member.last_name = 'Nair'
        self.member.save(update_fields=['first_name', 'last_name'])
        self.client.force_login(self.owner)
        self._enable_ai()

        captured = {}
        self._chat({'message': 'Who is on this team?'}, captured)
        refs = {entry['role']: entry['ref'] for entry in self._snapshot(captured)['members']}

        captured = {}
        response = self._chat({'message': 'Who is on this team?'}, captured, answer=json.dumps({
            'answer': f"The team is {refs['owner']} and {refs['member']}.",
            'action': None,
        }))
        self.assertEqual(response.status_code, 200)
        # The user reads real names inside the app...
        self.assertEqual(response.json()['answer'], 'The team is Alex Taylor and Priya Nair.')
        # ...while the provider only ever saw the placeholders.
        outbound = json.dumps(captured['body'])
        for identity in ('Alex', 'Taylor', 'Priya', 'Nair'):
            self.assertNotIn(identity, outbound)

    def test_prose_answer_names_members_inside_the_app(self):
        # Providers answer an open question in prose, not JSON, and that prose
        # carries placeholders just as a structured answer does. Every path out
        # of the parser has to translate them before the user reads it.
        self.owner.first_name = 'Alex'
        self.owner.last_name = 'Taylor'
        self.owner.save(update_fields=['first_name', 'last_name'])
        self.client.force_login(self.owner)
        self._enable_ai()

        captured = {}
        self._chat({'message': 'Who is overloaded?'}, captured)
        ref = self._snapshot(captured)['actor_ref']

        captured = {}
        response = self._chat(
            {'message': 'Who is overloaded?'},
            captured,
            answer=f'Based on the snapshot, {ref} is carrying three tasks.',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['answer'], 'Based on the snapshot, Alex Taylor is carrying three tasks.')
        self.assertNotIn('Alex', json.dumps(captured['body']))

    def test_task_can_be_assigned_to_a_member_from_the_roster_ref(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        self._chat({'message': 'What is the roster?'}, captured)
        other = next(entry for entry in self._snapshot(captured)['members'] if not entry['is_current_user'])

        captured = {}
        response = self._chat({'message': 'Create a task called Prepare launch notes.'}, captured, answer=json.dumps({
            'answer': 'I prepared that task for your confirmation.',
            'action': {
                'kind': 'task.create',
                'arguments': {'title': 'Prepare launch notes', 'assignee_ref': other['ref'], 'status': 'todo'},
            },
        }))
        self.assertEqual(response.status_code, 200)
        [proposal] = response.json()['pending_actions']
        self.assertIsNotNone(proposal, response.json().get('action_error'))

        confirm_url = reverse('workspace-ai-action', args=[self.workspace.id, proposal['id']])
        confirmed = self.client.post(confirm_url, data=json.dumps({'decision': 'confirm'}), content_type='application/json')
        self.assertEqual(confirmed.status_code, 200)
        task = Task.objects.get(workspace=self.workspace, title='Prepare launch notes')
        self.assertEqual(task.assignee_id, self.member.id)

    def test_task_title_returned_beside_arguments_is_normalized(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        self._chat({'message': 'What is the roster?'}, captured)
        other = next(entry for entry in self._snapshot(captured)['members'] if not entry['is_current_user'])

        captured = {}
        response = self._chat({'message': 'Go ahead and create it.'}, captured, answer=json.dumps({
            'answer': "Here's the task proposal for ZuriLoft UI, assigned to Gregory Ikhine.",
            'action': {
                'kind': 'task.create',
                'title': 'ZuriLoft UI',
                'arguments': {
                    'assignee_ref': other['ref'],
                    'status': 'todo',
                    'priority': 'normal',
                    'bucket': 'Backlog',
                },
            },
        }))
        self.assertEqual(response.status_code, 200)
        [proposal] = response.json()['pending_actions']
        self.assertIsNotNone(proposal, response.json().get('action_error'))
        self.assertEqual(proposal['summary'], 'Create task "ZuriLoft UI"')

        confirmed = self.client.post(
            reverse('workspace-ai-action', args=[self.workspace.id, proposal['id']]),
            data=json.dumps({'decision': 'confirm'}),
            content_type='application/json',
        )
        self.assertEqual(confirmed.status_code, 200)
        task = Task.objects.get(workspace=self.workspace, title='ZuriLoft UI')
        self.assertEqual(task.assignee_id, self.member.id)
        self.assertEqual(task.status, 'todo')
        self.assertEqual(task.priority, 'normal')
        self.assertEqual(task.bucket, 'Backlog')

    def test_chat_blocks_unknown_personal_identifiers_before_provider_egress(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'Send this to outside@example.com.'}, captured)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['code'], 'privacy_boundary')
        self.assertEqual(captured, {})

    def test_task_action_requires_confirmation_and_executes_once(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({
            'message': 'Create a task called Prepare launch notes and assign it to me.',
        }, captured, answer=json.dumps({
            'answer': 'I prepared that task for your confirmation.',
            'action': {
                'kind': 'task.create',
                'arguments': {'title': 'Prepare launch notes', 'assignee_ref': 'me', 'status': 'todo'},
            },
        }))
        self.assertEqual(response.status_code, 200)
        [proposal] = response.json()['pending_actions']
        self.assertEqual(proposal['status'], 'pending')
        self.assertEqual(Task.objects.filter(workspace=self.workspace).count(), 0)

        confirm_url = reverse('workspace-ai-action', args=[self.workspace.id, proposal['id']])
        confirmed = self.client.post(confirm_url, data=json.dumps({'decision': 'confirm'}), content_type='application/json')
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()['action']['status'], 'executed')
        self.assertEqual(Task.objects.filter(workspace=self.workspace, title='Prepare launch notes').count(), 1)

        repeated = self.client.post(confirm_url, data=json.dumps({'decision': 'confirm'}), content_type='application/json')
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(Task.objects.filter(workspace=self.workspace, title='Prepare launch notes').count(), 1)
        self.assertEqual(AiAction.objects.get(id=proposal['id']).status, 'executed')

    def test_project_action_is_confirmed_and_creates_the_project(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({
            'message': 'Create a project called Website refresh.',
        }, captured, answer=json.dumps({
            'answer': 'I prepared that project for your confirmation.',
            'action': {
                'kind': 'project.create',
                'arguments': {'name': 'Website refresh', 'status': 'planning'},
            },
        }))
        self.assertEqual(response.status_code, 200)
        [proposal] = response.json()['pending_actions']
        self.assertEqual(Project.objects.filter(workspace=self.workspace).count(), 0)

        confirmed = self.client.post(
            reverse('workspace-ai-action', args=[self.workspace.id, proposal['id']]),
            data=json.dumps({'decision': 'confirm'}),
            content_type='application/json',
        )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()['action']['status'], 'executed')
        self.assertTrue(Project.objects.filter(workspace=self.workspace, name='Website refresh').exists())

    def test_a_list_of_tasks_is_proposed_together_and_confirmed_one_by_one(self):
        # A week of work arrived one task per reply, so a plan took a dozen
        # round trips. One reply now carries the whole list, and the entries are
        # still separate proposals - each confirm runs the ordinary task endpoint.
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'Add my three launch tasks.'}, captured, answer=json.dumps({
            'answer': 'I prepared three tasks for your confirmation.',
            'actions': [
                {'kind': 'task.create', 'arguments': {'title': 'Write the brief'}},
                {'kind': 'task.create', 'arguments': {'title': 'Book the venue'}},
                {'kind': 'task.create', 'arguments': {'title': 'Send the invites'}},
            ],
        }))
        self.assertEqual(response.status_code, 200)
        proposals = response.json()['pending_actions']
        self.assertEqual([entry['summary'] for entry in proposals], [
            'Create task "Write the brief"',
            'Create task "Book the venue"',
            'Create task "Send the invites"',
        ])
        self.assertEqual(Task.objects.filter(workspace=self.workspace).count(), 0)

        for proposal in proposals:
            confirmed = self.client.post(
                reverse('workspace-ai-action', args=[self.workspace.id, proposal['id']]),
                data=json.dumps({'decision': 'confirm'}),
                content_type='application/json',
            )
            self.assertEqual(confirmed.status_code, 200)
            self.assertEqual(confirmed.json()['action']['status'], 'executed')

        self.assertEqual(
            sorted(Task.objects.filter(workspace=self.workspace).values_list('title', flat=True)),
            ['Book the venue', 'Send the invites', 'Write the brief'],
        )

    def test_single_action_response_is_still_accepted(self):
        # The prompt asks for an "actions" array, but a provider that answers
        # with the older single "action" object must not come back empty.
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'Create a task called Legacy shape.'}, captured, answer=json.dumps({
            'answer': 'I prepared that task for your confirmation.',
            'action': {'kind': 'task.create', 'arguments': {'title': 'Legacy shape'}},
        }))
        self.assertEqual(response.status_code, 200)
        [proposal] = response.json()['pending_actions']
        self.assertEqual(proposal['summary'], 'Create task "Legacy shape"')

    def test_a_list_longer_than_the_batch_cap_points_at_the_importer(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        # Derived from the cap rather than written out, so raising the cap does
        # not quietly turn this into a test of nothing.
        over = MAX_ACTION_BATCH + 2
        response = self._chat({'message': f'Add all {over} tasks.'}, captured, answer=json.dumps({
            'answer': 'Here are the tasks.',
            'actions': [
                {'kind': 'task.create', 'arguments': {'title': f'Task {index}'}}
                for index in range(over)
            ],
        }))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(len(body['pending_actions']), MAX_ACTION_BATCH)
        self.assertIn('continue', body['answer'])
        self.assertEqual(body['dropped'], 2)

    def test_a_month_of_daily_tasks_fits_in_one_reply(self):
        # A Monday-to-Friday October is about 22 tasks, which the old cap of 20
        # pushed to Import data with nothing to spare. The cap has to leave room
        # for a schedule that size.
        self.assertGreaterEqual(MAX_ACTION_BATCH, 40)

        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        scheduled = 22
        response = self._chat({'message': 'Add a weekday task for each of October.'}, captured, answer=json.dumps({
            'answer': 'I prepared the month for your confirmation.',
            'actions': [
                {'kind': 'task.create', 'arguments': {'title': f'Daily stand-up {index}'}}
                for index in range(scheduled)
            ],
        }))
        self.assertEqual(response.status_code, 200)
        # Every one is proposed rather than truncated and rerouted.
        self.assertEqual(len(response.json()['pending_actions']), scheduled)

    def test_the_snapshot_offers_a_read_window_and_never_a_capacity(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'What can you see?'}, captured)
        self.assertEqual(response.status_code, 200)

        prompt = captured['body']['messages'][0]['content']
        self.assertIn('"read_window"', prompt)
        # The old key was the whole problem: under "limits" the model read the
        # snapshot width as the workspace's capacity and told a user with 68
        # tasks that only 12 more would fit. There is no such cap.
        self.assertNotIn('"limits"', prompt)
        self.assertNotIn('"limits":', prompt)

        snapshot = json.loads(prompt.split('Workspace snapshot: ', 1)[1])
        window = snapshot['read_window']
        self.assertEqual(window['tasks_limit'], MAX_SNAPSHOT_TASKS)
        self.assertEqual(window['tasks_included'], snapshot['task_count'])
        # The note is what stops the number reading as a ceiling.
        self.assertIn('not a capacity', window['note'])

    def test_the_prompt_forbids_claiming_the_workspace_is_full(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        self._chat({'message': 'Add ten tasks.'}, captured)

        prompt = captured['body']['messages'][0]['content']
        self.assertIn('no ceiling on how many tasks', prompt)
        self.assertIn('never tell the user the workspace is full', prompt)
        self.assertIn('never refuse a create on those grounds', prompt)

    def test_one_bad_entry_does_not_discard_the_rest_of_the_list(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'Add two tasks.'}, captured, answer=json.dumps({
            'answer': 'I prepared two tasks.',
            'actions': [
                {'kind': 'task.create', 'arguments': {'title': 'Keep this one'}},
                {'kind': 'comment.create', 'arguments': {'task_id': 1}},
            ],
        }))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([entry['summary'] for entry in body['pending_actions']], ['Create task "Keep this one"'])
        self.assertIn('not supported', body['action_error'])

    def test_a_reply_cut_off_mid_json_still_reads_as_formatted_text(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        # What a long answer looks like when the token cap stops it inside the
        # object: no closing quote, no closing brace, escapes still in place.
        cut_off = '{"answer":"Found **57 tasks**.\\n\\n1. Stand-up \\u2014 P0\\n2. Review \\"weekly\\" \\u2014 P1\\n3. Sca'
        response = self._chat({'message': 'Pull the tasks.'}, {}, answer=cut_off)
        self.assertEqual(response.status_code, 200)
        answer = response.json()['answer']
        self.assertNotIn('{"answer"', answer)
        self.assertNotIn('\\n', answer)
        self.assertIn('Found **57 tasks**.\n\n1. Stand-up — P0\n2. Review "weekly" — P1', answer)

    def test_whole_actions_survive_a_reply_cut_off_inside_the_array(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        cut_off = (
            '{"answer":"Prepared the first tasks.","actions":['
            '{"kind":"task.create","arguments":{"title":"Stand-up"}},'
            '{"kind":"task.create","arguments":{"title":"Review"}},'
            '{"kind":"task.create","arguments":{"title":"Half writt'
        )
        response = self._chat({'message': 'Add them.'}, {}, answer=cut_off)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['answer'], 'Prepared the first tasks.')
        self.assertEqual(
            [entry['summary'] for entry in body['pending_actions']],
            ['Create task "Stand-up"', 'Create task "Review"'],
        )

    def test_a_task_the_question_names_is_seen_even_outside_the_recent_window(self):
        old = Task.objects.create(workspace=self.workspace, title='Quarterly invoice audit')
        for index in range(3):
            Task.objects.create(workspace=self.workspace, title=f'Recent chore {index}')
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        with mock.patch('tasks.ai_actions.MAX_SNAPSHOT_TASKS', 2):
            self._chat({'message': 'What is the state of the invoice audit?'}, captured)
        snapshot = json.loads(captured['body']['messages'][0]['content'].split('Workspace snapshot: ', 1)[1])
        titles = {row['title'] for row in snapshot['tasks']}
        self.assertIn('Quarterly invoice audit', titles)
        self.assertEqual(snapshot['read_window']['tasks_matching_the_question'], 1)
        self.assertEqual(len(titles), 3)
        self.assertTrue(Task.objects.filter(id=old.id).exists())

    def test_a_manager_can_have_zuri_archive_a_task_after_confirming(self):
        manager = User.objects.create_user(username='arch-manager@example.com', email='arch-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        task = Task.objects.create(workspace=self.workspace, title='Park this')
        response = self._delete_proposal(manager, [{'kind': 'task.archive', 'arguments': {'task_id': task.id}}])
        proposal = response.json()['pending_actions'][0]
        self.assertIn('can be restored', proposal['summary'])
        task.refresh_from_db()
        self.assertNotEqual(task.state, 'archived')
        self.assertEqual(self._confirm(proposal['id']).status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.state, 'archived')

    def test_a_member_cannot_have_zuri_archive_a_task(self):
        task = Task.objects.create(workspace=self.workspace, title='Not yours to park')
        response = self._delete_proposal(self.member, [{'kind': 'task.archive', 'arguments': {'task_id': task.id}}])
        self.assertEqual(response.json()['pending_actions'], [])
        self.assertIn('owners and managers', response.json()['action_error'])

    def _library(self, method='get', payload=None):
        url = reverse('workspace-ai-library', args=[self.workspace.id])
        if method == 'put':
            return self.client.put(url, data=json.dumps(payload), content_type='application/json')
        return self.client.get(url)

    def test_saved_chats_round_trip_and_stay_with_the_person_who_saved_them(self):
        chat = {'id': 'abc1', 'title': 'Plan', 'folder': 'Website', 'updatedAt': '2026-10-06T09:00:00Z',
                'turns': [{'role': 'user', 'content': 'Hi', 'attachment': {'name': 'a.docx', 'url': ''}}, {'role': 'assistant', 'content': 'Hello'}]}
        self.client.force_login(self.owner)
        saved = self._library('put', {'chats': [chat], 'folders': ['Website']})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self._library().json()['chats'][0]['turns'][0]['attachment']['name'], 'a.docx')
        self.assertEqual(self._library().json()['folders'], ['Website'])

        manager = User.objects.create_user(username='lib-manager@example.com', email='lib-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        self.client.force_login(manager)
        self.assertEqual(self._library().json()['chats'], [])

    def test_a_saved_chat_library_is_cleaned_and_bounded(self):
        self.client.force_login(self.owner)
        chats = [{'id': f'c{index}', 'title': 'T' * 500, 'folder': 'Nope', 'turns': [{'role': 'user', 'content': 'x' * 30000}] * 20} for index in range(40)]
        chats.append({'id': 'empty', 'turns': []})
        saved = self._library('put', {'chats': chats, 'folders': ['A', 'a', ' ', 'B']})
        self.assertEqual(saved.status_code, 200)
        from .models import AiChatLibrary

        kept = saved.json()['chats']
        self.assertTrue(0 < len(kept) < 40)  # over the size cap, so the oldest go rather than the save failing
        self.assertLessEqual(len(json.dumps(kept)), 5_000_000)
        AiChatLibrary.objects.all().delete()

        small = [{'id': f'c{index}', 'title': 'T' * 500, 'folder': 'Nope', 'turns': [{'role': 'user', 'content': 'x' * 100}, {'role': 'system', 'content': 'bad'}]} for index in range(60)]
        saved = self._library('put', {'chats': small, 'folders': ['A', 'a', ' ', 'B']}).json()
        self.assertEqual(len(saved['chats']), 60)
        self.assertEqual(saved['folders'], ['A', 'B'])
        self.assertEqual(len(saved['chats'][0]['title']), 120)
        self.assertEqual(saved['chats'][0]['folder'], '')
        self.assertEqual(len(saved['chats'][0]['turns']), 1)

    def test_saved_chats_need_use_ai_and_a_workspace_membership(self):
        outsider = User.objects.create_user(username='lib-outsider@example.com', email='lib-outsider@example.com', password='secure-pass-123')
        self.client.force_login(outsider)
        self.assertIn(self._library().status_code, (403, 404))
        limited = User.objects.create_user(username='lib-limited@example.com', email='lib-limited@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=limited, role='manager', permissions=[])
        self.client.force_login(limited)
        self.assertEqual(self._library().status_code, 403)

    def _deepseek_chat(self, replies):
        """Chat through DeepSeek with each outbound body recorded; `replies` are returned or raised in turn."""
        from urllib.error import HTTPError

        setting = self._enable_ai()
        setting.ai_default_provider = 'deepseek'
        setting.ai_enabled_providers = ['deepseek']
        setting.save()
        bodies = []
        queue = iter(replies)

        class _Ok:
            def __init__(self, text):
                self.text = text

            def read(self):
                return json.dumps({'choices': [{'message': {'content': self.text}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            bodies.append(json.loads(request.data.decode()))
            nxt = next(queue)
            if isinstance(nxt, str):
                return _Ok(nxt)
            raise nxt

        self.client.force_login(self.owner)
        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', fake_urlopen):
            with mock.patch.dict('os.environ', {'DEEPSEEK_API_KEY': 'sk-test-key'}):
                response = self.client.post(
                    reverse('workspace-ai-chat', args=[self.workspace.id]),
                    data=json.dumps({'message': 'Hello'}), content_type='application/json',
                )
        return response, bodies, HTTPError

    def test_deepseek_is_asked_not_to_spend_its_answer_allowance_thinking(self):
        response, bodies, _ = self._deepseek_chat([json.dumps({'answer': 'Hi.', 'actions': None})])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(bodies[0]['thinking'], {'type': 'disabled'})

    def test_a_model_that_refuses_the_thinking_switch_is_asked_again_without_it(self):
        import io
        from urllib.error import HTTPError

        refusal = HTTPError('http://x', 400, 'Bad Request', {}, io.BytesIO(b'{"error":{"message":"Unknown parameter: thinking"}}'))
        response, bodies, _ = self._deepseek_chat([refusal, json.dumps({'answer': 'Hi.', 'actions': None})])
        self.assertEqual(response.status_code, 200)
        self.assertIn('thinking', bodies[0])
        self.assertNotIn('thinking', bodies[1])

    def test_a_timeout_on_the_second_try_reports_an_empty_reply_not_an_outage(self):
        response, _, _ = self._deepseek_chat(['', TimeoutError('timed out')])
        self.assertEqual(response.status_code, 200)
        self.assertIn('empty response', response.json()['answer'])

    def test_comments_and_documents_the_question_names_reach_zuri_redacted(self):
        from .models import TaskComment, WorkspaceDocument

        task = Task.objects.create(workspace=self.workspace, title='Venue booking')
        TaskComment.objects.create(task=task, author=self.member, body='Agreed the marquee deposit is due Friday, call 08012345678 to confirm.')
        TaskComment.objects.create(task=task, author=self.member, body='Unrelated chatter about lunch.')
        WorkspaceDocument.objects.create(workspace=self.workspace, title='Event notes', content={'html': '<p>The marquee supplier wants a <b>signed contract</b>.</p>'}, created_by=self.owner)
        WorkspaceDocument.objects.create(workspace=self.workspace, title='Other', content={'html': '<p>Nothing relevant.</p>'}, created_by=self.owner)
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'What did we decide about the marquee?'}, captured)
        self.assertEqual(response.status_code, 200)
        prompt = captured['body']['messages'][0]['content']
        snapshot = json.loads(prompt.split('Workspace snapshot: ', 1)[1])
        comments = snapshot['comments_matching_the_question']
        self.assertEqual(len(comments), 1)
        self.assertIn('marquee deposit', comments[0]['text'])
        self.assertNotIn('08012345678', comments[0]['text'])
        self.assertEqual(comments[0]['task'], 'Venue booking')
        documents = snapshot['documents_matching_the_question']
        self.assertEqual([item['title'] for item in documents], ['Event notes'])
        self.assertIn('signed contract', documents[0]['excerpt'])
        self.assertNotIn('<b>', documents[0]['excerpt'])

    def test_a_question_that_names_nothing_carries_no_comments_or_documents(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        self._chat({'message': 'Hi'}, captured)
        snapshot = json.loads(captured['body']['messages'][0]['content'].split('Workspace snapshot: ', 1)[1])
        self.assertEqual(snapshot['comments_matching_the_question'], [])
        self.assertEqual(snapshot['documents_matching_the_question'], [])

    def _chat_as(self, user):
        self.client.force_login(user)
        setting = self._enable_ai()
        setting.ai_user_ids = [self.member.id]
        setting.save()
        return self._chat({'message': 'Hello there'}, {})

    def test_the_daily_limit_stops_a_member_but_never_the_owner(self):
        setting = self._enable_ai()
        setting.ai_daily_limit = 2
        setting.save()
        self.assertEqual(self._chat_as(self.member).status_code, 200)
        self.assertEqual(self._chat_as(self.member).status_code, 200)
        blocked = self._chat_as(self.member)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()['code'], 'ai_daily_limit')
        for _ in range(3):
            self.assertEqual(self._chat_as(self.owner).status_code, 200)

    def test_only_an_answered_message_is_counted_with_its_tokens(self):
        from .models import AiUsage

        self.client.force_login(self.owner)
        self._enable_ai()

        class _Reply:
            def read(self):
                return json.dumps({'choices': [{'message': {'content': 'Hi.'}}], 'usage': {'prompt_tokens': 120, 'completion_tokens': 30}}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', lambda request, timeout=None: _Reply()):
            with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test-key'}):
                self.client.post(reverse('workspace-ai-chat', args=[self.workspace.id]), data=json.dumps({'message': 'Hello'}), content_type='application/json')
        row = AiUsage.objects.get(workspace=self.workspace, user=self.owner)
        self.assertEqual((row.messages, row.prompt_tokens, row.completion_tokens), (1, 120, 30))

    def test_usage_is_shown_only_to_people_who_manage_access_and_the_limit_is_theirs_to_set(self):
        self._chat_as(self.owner)
        usage = self.client.get(reverse('workspace-ai-usage', args=[self.workspace.id]))
        self.assertEqual(usage.status_code, 200)
        self.assertEqual(usage.json()['users'][0]['today'], 1)

        environment = mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test-key'})
        environment.start()
        self.addCleanup(environment.stop)
        saved = self.patch({'ai_daily_limit': 25})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()['settings']['ai_daily_limit'], 25)
        self.assertEqual(self.patch({'ai_daily_limit': 'many'}).status_code, 400)
        self.assertEqual(self.patch({'ai_daily_limit': 99999}).status_code, 400)

        manager = User.objects.create_user(username='use-manager@example.com', email='use-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager', permissions=['use_ai', 'manage_ai_providers'])
        self.client.force_login(manager)
        self.assertEqual(self.client.get(reverse('workspace-ai-usage', args=[self.workspace.id])).status_code, 403)
        self.assertEqual(self.patch({'ai_daily_limit': 5}).status_code, 403)
        # Sending back the value it already holds is not a change.
        self.assertEqual(self.patch({'ai_daily_limit': 25}).status_code, 200)

    def _deleted_task_action(self):
        task = Task.objects.create(workspace=self.workspace, title='Bring me back', description='Details', priority='high', bucket='Backlog', labels=['x'])
        response = self._delete_proposal(self.owner, [{'kind': 'task.delete', 'arguments': {'task_id': task.id}}])
        action_id = response.json()['pending_actions'][0]['id']
        self.assertEqual(self._confirm(action_id).status_code, 200)
        self.assertFalse(Task.objects.filter(id=task.id).exists())
        return action_id

    def test_a_confirmed_task_delete_can_be_undone_once_by_the_owner(self):
        action_id = self._deleted_task_action()
        undone = self._confirm(action_id, 'undo')
        self.assertEqual(undone.status_code, 200)
        back = Task.objects.get(workspace=self.workspace, title='Bring me back')
        self.assertEqual((back.description, back.priority, back.labels), ('Details', 'high', ['x']))
        self.assertEqual(self._confirm(action_id, 'undo').status_code, 409)

    def test_a_delete_cannot_be_undone_after_a_day(self):
        from datetime import timedelta
        from django.utils import timezone

        action_id = self._deleted_task_action()
        AiAction.objects.filter(id=action_id).update(resolved_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(self._confirm(action_id, 'undo').status_code, 409)
        self.assertFalse(Task.objects.filter(title='Bring me back').exists())

    def test_only_a_delete_can_be_undone(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        response = self._chat({'message': 'Add one.'}, {}, answer=json.dumps({'answer': 'Ok', 'actions': [{'kind': 'task.create', 'arguments': {'title': 'Plain'}}]}))
        action_id = response.json()['pending_actions'][0]['id']
        self._confirm(action_id)
        self.assertEqual(self._confirm(action_id, 'undo').status_code, 409)

    def test_an_empty_provider_reply_is_asked_for_again_before_giving_up(self):
        self.client.force_login(self.owner)
        self._enable_ai()
        bodies = []

        class _Reply:
            def __init__(self, content):
                self.content = content

            def read(self):
                return json.dumps({'choices': [{'message': {'content': self.content}, 'finish_reason': 'length'}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        replies = iter([_Reply(None), _Reply(json.dumps({'answer': 'Yes, as the owner I can propose deletes.', 'actions': None}))])

        def fake_urlopen(request, timeout=None):
            bodies.append(json.loads(request.data.decode()))
            return next(replies)

        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', fake_urlopen):
            with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test-key'}):
                response = self.client.post(
                    reverse('workspace-ai-chat', args=[self.workspace.id]),
                    data=json.dumps({'message': 'Can you delete tasks?'}), content_type='application/json',
                )
        self.assertEqual(response.status_code, 200)
        self.assertIn('propose deletes', response.json()['answer'])
        # The retry is the one without the output cap, which a reasoning model can burn through.
        self.assertIn('max_tokens', bodies[0])
        self.assertNotIn('max_tokens', bodies[1])

    def _delete_proposal(self, actor, actions):
        self.client.force_login(actor)
        setting = self._enable_ai()
        # A plain member only reaches Zuri when the owner has put them on the allowlist.
        setting.ai_user_ids = [actor.id]
        setting.save()
        return self._chat({'message': 'Delete it.'}, {}, answer=json.dumps({'answer': 'Ready.', 'actions': actions}))

    def _confirm(self, action_id, decision='confirm'):
        return self.client.post(
            reverse('workspace-ai-action', args=[self.workspace.id, action_id]),
            data=json.dumps({'decision': decision}), content_type='application/json',
        )

    def test_only_the_owner_can_have_zuri_propose_a_delete(self):
        manager = User.objects.create_user(username='del-manager@example.com', email='del-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        task = Task.objects.create(workspace=self.workspace, title='Keep me')
        project = Project.objects.create(workspace=self.workspace, name='Keep project')
        for actor in (manager, self.member):
            response = self._delete_proposal(actor, [
                {'kind': 'task.delete', 'arguments': {'task_id': task.id}},
                {'kind': 'project.delete', 'arguments': {'project_id': project.id}},
            ])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['pending_actions'], [])
            self.assertIn('owner', response.json()['action_error'])
        self.assertFalse(AiAction.objects.filter(workspace=self.workspace, kind__in=['task.delete', 'project.delete']).exists())
        self.assertTrue(Task.objects.filter(id=task.id).exists())

    def test_an_owner_delete_waits_for_confirmation_and_warns(self):
        task = Task.objects.create(workspace=self.workspace, title='Remove me')
        response = self._delete_proposal(self.owner, [{'kind': 'task.delete', 'arguments': {'task_id': task.id}}])
        proposal = response.json()['pending_actions'][0]
        self.assertIn('removed for good', proposal['summary'])
        self.assertTrue(Task.objects.filter(id=task.id).exists())

        cancelled = self._confirm(proposal['id'], 'cancel')
        self.assertEqual(cancelled.json()['action']['status'], 'cancelled')
        self.assertTrue(Task.objects.filter(id=task.id).exists())

        again = self._delete_proposal(self.owner, [{'kind': 'task.delete', 'arguments': {'task_id': task.id}}])
        confirmed = self._confirm(again.json()['pending_actions'][0]['id'])
        self.assertEqual(confirmed.status_code, 200)
        self.assertFalse(Task.objects.filter(id=task.id).exists())

    def test_an_owner_can_have_zuri_delete_a_project_after_confirming(self):
        project = Project.objects.create(workspace=self.workspace, name='Old project')
        response = self._delete_proposal(self.owner, [{'kind': 'project.delete', 'arguments': {'project_id': project.id}}])
        proposal = response.json()['pending_actions'][0]
        self.assertIn('Old project', proposal['summary'])
        self.assertIn('cannot be undone', proposal['summary'])
        self.assertTrue(Project.objects.filter(id=project.id).exists())
        self.assertEqual(self._confirm(proposal['id']).status_code, 200)
        self.assertFalse(Project.objects.filter(id=project.id).exists())

    def test_a_delete_is_refused_at_confirm_time_if_the_owner_was_demoted(self):
        task = Task.objects.create(workspace=self.workspace, title='Still here')
        co_owner = User.objects.create_user(username='co-owner@example.com', email='co-owner@example.com', password='secure-pass-123')
        membership = Membership.objects.create(workspace=self.workspace, user=co_owner, role='owner')
        response = self._delete_proposal(co_owner, [{'kind': 'task.delete', 'arguments': {'task_id': task.id}}])
        proposal = response.json()['pending_actions'][0]
        membership.role = 'manager'
        membership.save()
        refused = self._confirm(proposal['id'])
        self.assertEqual(refused.status_code, 403)
        self.assertTrue(Task.objects.filter(id=task.id).exists())

    def test_a_delete_cannot_reach_another_workspaces_task(self):
        other = Workspace.objects.create(name='Other', slug='other-ws')
        foreign = Task.objects.create(workspace=other, title='Not yours')
        response = self._delete_proposal(self.owner, [{'kind': 'task.delete', 'arguments': {'task_id': foreign.id}}])
        self.assertEqual(response.json()['pending_actions'], [])
        self.assertTrue(Task.objects.filter(id=foreign.id).exists())

    def test_the_snapshot_shows_workstreams_and_buckets_and_a_task_lands_in_its_workstream(self):
        from .models import LookupValue, PlanBucket

        daily = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Daily operations', slug='daily-operations')
        other = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Support', slug='support')
        PlanBucket.objects.create(workspace=self.workspace, workstream=other, name='Not done')
        PlanBucket.objects.create(workspace=self.workspace, workstream=daily, name='Not done')
        self.client.force_login(self.owner)
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'Add a task to Daily operations.'}, captured, answer=json.dumps({
            'answer': 'Prepared.',
            'actions': [{'kind': 'task.create', 'arguments': {'title': 'Open the shop', 'workstream_id': daily.id, 'bucket': 'Not done'}}],
        }))
        snapshot = json.loads(captured['body']['messages'][0]['content'].split('Workspace snapshot: ', 1)[1])
        self.assertEqual({item['name'] for item in snapshot['workstreams']}, {'Daily operations', 'Support'})
        self.assertIn(('Not done', None, daily.id), {(item['name'], item['project_id'], item['workstream_id']) for item in snapshot['buckets']})
        self.assertTrue(snapshot['actor_is_owner'])

        confirmed = self._confirm(response.json()['pending_actions'][0]['id'])
        self.assertEqual(confirmed.status_code, 200)
        created = Task.objects.get(title='Open the shop')
        self.assertEqual(created.workstream_ref_id, daily.id)

    def test_an_unknown_workstream_is_rejected_when_proposed(self):
        response = self._delete_proposal(self.owner, [{'kind': 'task.create', 'arguments': {'title': 'Lost', 'workstream_id': 99999}}])
        self.assertEqual(response.json()['pending_actions'], [])
        self.assertIn('Workstream', response.json()['action_error'])

    def test_action_proposal_is_rejected_when_the_member_lacks_permission(self):
        manager = User.objects.create_user(username='limited-manager@example.com', email='limited-manager@example.com', password='secure-pass-123')
        # `use_ai` is held so the request reaches the assistant at all; the
        # rejection under test is the action-level one for `create_projects`.
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager', permissions=['use_ai'])
        self.client.force_login(manager)
        self._enable_ai()
        captured = {}
        response = self._chat({
            'message': 'Create a project called Not allowed.',
        }, captured, answer=json.dumps({
            'answer': 'I prepared that project for your confirmation.',
            'action': {
                'kind': 'project.create',
                'arguments': {'name': 'Not allowed'},
            },
        }))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['pending_actions'], [])
        self.assertIn('permission', response.json()['action_error'])
        self.assertFalse(AiAction.objects.filter(workspace=self.workspace, requested_by=manager).exists())

    def test_members_can_read_settings_but_only_leaders_can_change_them(self):
        self.client.force_login(self.member)
        read = self.client.get(self.url)
        self.assertEqual(read.status_code, 200)
        self.assertFalse(read.json()['can_manage'])
        self.assertEqual(self.patch({'ai_enabled': True}).status_code, 403)

        self.client.force_login(self.owner)
        self.assertTrue(self.client.get(self.url).json()['can_manage'])

    def test_enabling_a_provider_without_a_saved_key_is_rejected(self):
        self.client.force_login(self.owner)
        rejected = self.patch({'ai_enabled_providers': ['claude']})
        self.assertEqual(rejected.status_code, 400)
        self.assertIn('Claude', rejected.json()['error'])
        self.workspace.settings.refresh_from_db()
        self.assertEqual(self.workspace.settings.ai_enabled_providers, [])

    def test_saving_a_key_lets_the_provider_be_enabled_and_never_returns_it(self):
        self.client.force_login(self.owner)
        saved = self.patch({'ai_enabled_providers': ['claude'], 'provider_config': {'claude': {'api_key': 'sk-secret-value'}}})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()['settings']['ai_enabled_providers'], ['claude'])
        self.assertTrue(saved.json()['providers']['claude'])
        self.assertNotIn('sk-secret-value', saved.content.decode())
        self.assertEqual(saved.json()['provider_config']['claude']['key_hint'], '••••alue')

        cleared = self.patch({'ai_enabled_providers': [], 'provider_config': {'claude': {'clear_api_key': True}}})
        self.assertEqual(cleared.status_code, 200)
        self.assertFalse(cleared.json()['providers']['claude'])

    def test_base_url_must_be_https(self):
        self.client.force_login(self.owner)
        rejected = self.patch({'provider_config': {'openai': {'base_url': 'http://internal.example.com/v1'}}})
        self.assertEqual(rejected.status_code, 400)
        self.assertIn('HTTPS', rejected.json()['error'])

    def test_manager_without_use_ai_cannot_reach_the_assistant(self):
        manager = User.objects.create_user(username='ai-manager@example.com', email='ai-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager', permissions=['view_reports'])
        self._enable_ai()
        self.client.force_login(manager)
        captured = {}
        response = self._chat({'message': 'Hello'}, captured)
        self.assertEqual(response.status_code, 403)
        # The request is refused before the provider call, so nothing is spent
        # and no workspace data leaves the server.
        self.assertEqual(captured, {})


def minimal_pdf_bytes(text='Quarterly report'):
    """A one-page PDF carrying a real text layer.

    Hand-assembled because the project has no PDF writer dependency, and the
    fixture only has to be a file pypdf can find text in.
    """
    content = f'BT /F1 24 Tf 72 700 Td ({text}) Tj ET'.encode('ascii')
    objects = [
        b'<</Type/Catalog/Pages 2 0 R>>',
        b'<</Type/Pages/Kids[3 0 R]/Count 1>>',
        b'<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>',
        b'<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>',
        b'<</Length ' + str(len(content)).encode() + b'>>stream\n' + content + b'\nendstream',
    ]
    out = bytearray(b'%PDF-1.4\n')
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f'{number} 0 obj\n'.encode() + body + b'\nendobj\n'
    xref_at = len(out)
    count = len(objects) + 1
    out += f'xref\n0 {count}\n'.encode() + b'0000000000 65535 f \n'
    for offset in offsets:
        out += f'{offset:010d} 00000 n \n'.encode()
    out += f'trailer\n<</Size {count}/Root 1 0 R>>\nstartxref\n{xref_at}\n%%EOF\n'.encode()
    return bytes(out)


class DocumentExtractionTests(TestCase):
    """Extraction is text handling only, so it runs without touching the API."""

    def _extract(self, name, data):
        return extract_document_text(SimpleUploadedFile(name, data), name)

    def test_reads_plain_text_and_delimited_files(self):
        self.assertEqual(self._extract('notes.md', b'# Title\n\nSome notes.')['text'], '# Title\n\nSome notes.')
        self.assertEqual(self._extract('data.csv', b'a,b\n1,2')['text'], 'a,b\n1,2')

    def test_reads_spreadsheets_with_their_sheet_names(self):
        import openpyxl

        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = 'Q3'
        sheet.append(['Region', 'Revenue'])
        sheet.append(['EMEA', 120])
        buffer = io.BytesIO()
        workbook.save(buffer)

        text = self._extract('book.xlsx', buffer.getvalue())['text']
        self.assertIn('[Sheet: Q3]', text)
        self.assertIn('EMEA | 120', text)

    def test_reads_word_paragraphs_and_tables(self):
        import docx

        document = docx.Document()
        document.add_paragraph('Executive summary')
        table = document.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text = 'Owner'
        table.rows[0].cells[1].text = 'Ada'
        buffer = io.BytesIO()
        document.save(buffer)

        text = self._extract('brief.docx', buffer.getvalue())['text']
        self.assertIn('Executive summary', text)
        self.assertIn('Owner | Ada', text)

    def test_reads_a_pdf_with_a_text_layer(self):
        text = self._extract('report.pdf', minimal_pdf_bytes())['text']
        self.assertIn('[Page 1]', text)
        self.assertIn('Quarterly report', text)

    def test_explains_a_pdf_with_no_text_layer_instead_of_returning_nothing(self):
        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        buffer = io.BytesIO()
        writer.write(buffer)

        result = self._extract('scan.pdf', buffer.getvalue())
        self.assertEqual(result['text'], '')
        self.assertIn('no text layer', result['reason'])

    def test_explains_a_password_protected_pdf(self):
        from pypdf import PdfWriter

        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        writer.encrypt('secret')
        buffer = io.BytesIO()
        writer.write(buffer)

        result = self._extract('locked.pdf', buffer.getvalue())
        self.assertEqual(result['text'], '')
        self.assertIn('password-protected', result['reason'])

    def test_names_the_format_it_cannot_read(self):
        result = self._extract('legacy.doc', b'\xd0\xcf\x11\xe0garbage')
        self.assertIn('legacy binary Word format', result['reason'])
        self.assertIn('archives', self._extract('bundle.zip', b'PK\x03\x04junk')['reason'])

    def test_reports_an_empty_file_rather_than_an_empty_summary(self):
        result = self._extract('empty.txt', b'   ')
        self.assertEqual(result['text'], '')
        self.assertIn('no readable text', result['reason'])

    def test_truncates_a_document_longer_than_the_ceiling(self):
        result = self._extract('big.txt', b'x' * (DOCUMENT_MAX_CHARS + 500))
        self.assertEqual(len(result['text']), DOCUMENT_MAX_CHARS)
        self.assertTrue(result['truncated'])

    def test_reports_missing_ocr_instead_of_crashing(self):
        import pytesseract
        from PIL import Image, ImageDraw

        image = Image.new('RGB', (220, 60), 'white')
        ImageDraw.Draw(image).text((10, 20), 'Invoice 42', fill='black')
        buffer = io.BytesIO()
        image.save(buffer, format='PNG')

        result = self._extract('shot.png', buffer.getvalue())
        try:
            pytesseract.get_tesseract_version()
        except Exception:
            self.assertEqual(result['text'], '')
            self.assertIn('recognition is not installed', result['reason'])
        else:
            self.assertIn('Invoice', result['text'])


class DocumentRedactionTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='redact-owner@example.com', email='redact-owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='redact-member@example.com', email='redact-member@example.com', password='secure-pass-123', first_name='Ada', last_name='Lovelace')
        self.workspace = Workspace.objects.create(name='Redaction Workspace', slug='redaction-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')

    def test_replaces_a_workspace_identity_with_its_member_placeholder(self):
        registry = PrivacyRegistry(self.workspace.id, self.owner)
        text, counts = registry.redact('Prepared by Ada Lovelace for the team.')
        self.assertIn('[MEMBER_2]', text)
        self.assertNotIn('Ada', text)
        self.assertEqual(counts, {})

    def test_replaces_personal_data_with_numbered_placeholders(self):
        registry = PrivacyRegistry(self.workspace.id, self.owner)
        text, counts = registry.redact('Mail a@acme.co.uk and b@acme.co.uk, or call +44 20 7946 0958.')
        self.assertIn('[EMAIL_1]', text)
        self.assertIn('[EMAIL_2]', text)
        self.assertIn('[PHONE_1]', text)
        self.assertEqual(counts['EMAIL'], 2)
        self.assertEqual(counts['PHONE'], 1)
        self.assertNotIn('acme.co.uk', text)

    def test_redacts_where_protect_would_refuse_the_whole_message(self):
        # This is the whole point of the document path: the same text that makes
        # the chat boundary refuse outright is read after redaction instead.
        registry = PrivacyRegistry(self.workspace.id, self.owner)
        document = 'Contact the account holder on 123-45-6789.'
        with self.assertRaises(PrivacyBoundaryError):
            registry.protect(document)
        text, counts = registry.redact(document)
        self.assertIn('[SSN_1]', text)
        self.assertEqual(counts['SSN'], 1)

    def test_leaves_ordinary_prose_untouched(self):
        registry = PrivacyRegistry(self.workspace.id, self.owner)
        prose = 'Revenue rose 12 per cent in Q3 across 4 regions.'
        text, counts = registry.redact(prose)
        self.assertEqual(text, prose)
        self.assertEqual(counts, {})


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class ZuriDocumentChatTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='zuri-doc-owner@example.com', email='zuri-doc-owner@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Zuri Document Workspace', slug='zuri-document-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        self.other_workspace = Workspace.objects.create(name='Elsewhere', slug='elsewhere')
        Membership.objects.create(workspace=self.other_workspace, user=self.owner, role='owner')
        blank_keys = {name: '' for name in ('OPENAI_API_KEY', 'AI_API_KEY', 'ANTHROPIC_API_KEY', 'KIMI_API_KEY', 'DEEPSEEK_API_KEY')}
        environment = mock.patch.dict('os.environ', blank_keys)
        environment.start()
        self.addCleanup(environment.stop)
        self.client.force_login(self.owner)

    def _enable_ai(self):
        from .workspace_tools import _setting

        setting = _setting(self.workspace.id)
        setting.ai_enabled = True
        setting.ai_default_provider = 'openai'
        setting.ai_enabled_providers = ['openai']
        setting.save()
        return setting

    def _attach(self, name, data, workspace=None):
        return WorkspaceFile.objects.create(
            workspace=workspace or self.workspace,
            file=SimpleUploadedFile(name, data),
            original_name=name,
            size=len(data),
            uploaded_by=self.owner,
        )

    def _chat(self, payload, captured, answer='ok'):
        class _Response:
            def read(self):
                return json.dumps({'choices': [{'message': {'content': answer}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            captured['body'] = json.loads(request.data.decode())
            return _Response()

        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', fake_urlopen):
            with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test-key'}):
                return self.client.post(
                    reverse('workspace-ai-chat', args=[self.workspace.id]),
                    data=json.dumps(payload),
                    content_type='application/json',
                )

    def test_document_text_reaches_the_prompt_as_its_own_section(self):
        self._enable_ai()
        item = self._attach('report.pdf', minimal_pdf_bytes())
        captured = {}
        response = self._chat({'message': 'What does this say?', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        system = captured['body']['messages'][0]['content']
        self.assertIn('BEGIN DOCUMENT', system)
        self.assertIn('Quarterly report', system)
        self.assertEqual(response.json()['document']['name'], 'report.pdf')
        self.assertTrue(response.json()['document']['ok'])

    def test_a_task_list_in_a_spreadsheet_reaches_the_prompt_row_by_row(self):
        import io as _io
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = 'Tasks'
        sheet.append(['Task', 'Owner', 'Priority'])
        sheet.append(['Publish Academy calendar', 'Training lead', 'P0'])
        sheet.append(['Prepare Lagos prospect list', 'Marketing lead', 'P0'])
        buffer = _io.BytesIO()
        workbook.save(buffer)
        self._enable_ai()
        item = self._attach('plan.xlsx', buffer.getvalue())
        captured = {}
        response = self._chat({'message': 'Pull the tasks.', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        system = captured['body']['messages'][0]['content']
        self.assertIn('Publish Academy calendar', system)
        self.assertIn('Prepare Lagos prospect list', system)
        self.assertTrue(response.json()['document']['ok'])

    def test_a_task_list_in_a_word_document_reaches_the_prompt(self):
        import io as _io
        from docx import Document

        document = Document()
        document.add_heading('Weekly recurring', level=1)
        document.add_paragraph('Weekly Revenue and Priorities Review - founder - P0')
        table = document.add_table(rows=2, cols=2)
        table.rows[0].cells[0].text = 'Task'
        table.rows[0].cells[1].text = 'Role'
        table.rows[1].cells[0].text = 'Case study capture'
        table.rows[1].cells[1].text = 'marketing'
        buffer = _io.BytesIO()
        document.save(buffer)
        self._enable_ai()
        item = self._attach('plan.docx', buffer.getvalue())
        captured = {}
        response = self._chat({'message': 'Pull the tasks.', 'file_id': item.id}, captured)

        system = captured['body']['messages'][0]['content']
        self.assertIn('Weekly Revenue and Priorities Review', system)
        self.assertIn('Case study capture', system)

    def test_personal_data_in_a_document_is_replaced_before_it_leaves(self):
        self._enable_ai()
        item = self._attach('contacts.txt', b'Escalate to ops@acme.co.uk if it recurs.')
        captured = {}
        response = self._chat({'message': 'Who do I escalate to?', 'file_id': item.id}, captured)

        system = captured['body']['messages'][0]['content']
        self.assertIn('[EMAIL_1]', system)
        self.assertNotIn('ops@acme.co.uk', system)
        self.assertEqual(response.json()['document']['redacted']['EMAIL'], 1)

    def test_an_attachment_can_stand_in_for_an_empty_message(self):
        self._enable_ai()
        item = self._attach('report.pdf', minimal_pdf_bytes())
        captured = {}
        response = self._chat({'message': '', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured['body']['messages'][-1]['content'], 'Summarise the attached document.')

    def test_an_empty_message_without_an_attachment_is_still_rejected(self):
        self._enable_ai()
        captured = {}
        self.assertEqual(self._chat({'message': ''}, captured).status_code, 400)
        self.assertEqual(captured, {})

    def test_an_unreadable_attachment_is_reported_without_breaking_the_turn(self):
        self._enable_ai()
        item = self._attach('bundle.zip', b'PK\x03\x04junk')
        captured = {}
        response = self._chat({'message': 'Read this', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['document']['ok'])
        self.assertIn('archives', response.json()['document']['reason'])
        self.assertNotIn('BEGIN DOCUMENT', captured['body']['messages'][0]['content'])

    def _png(self, size=(40, 24), colour='white'):
        from PIL import Image

        buffer = io.BytesIO()
        Image.new('RGB', size, colour).save(buffer, format='PNG')
        return buffer.getvalue()

    def test_an_image_reaches_the_model_as_a_picture(self):
        # OCR is a lossy stand-in for a picture: a screenshot of a chart, a form
        # or a layout comes through as rubble. A model that can see gets the
        # image itself instead.
        self._enable_ai()
        item = self._attach('dashboard.png', self._png())
        captured = {}
        response = self._chat({'message': 'What does this show?', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        content = captured['body']['messages'][-1]['content']
        self.assertIsInstance(content, list)
        self.assertEqual(content[0], {'type': 'text', 'text': 'What does this show?'})
        self.assertEqual(content[1]['type'], 'image_url')
        self.assertTrue(content[1]['image_url']['url'].startswith('data:image/png;base64,'))
        # The picture is not also pasted in as text beside the system prompt.
        self.assertNotIn('BEGIN DOCUMENT', captured['body']['messages'][0]['content'])
        self.assertIn('AN IMAGE ATTACHED BY THE USER', captured['body']['messages'][0]['content'])
        self.assertTrue(response.json()['document']['image'])

    def test_a_model_without_vision_keeps_the_text_path_it_had(self):
        from .workspace_tools import _setting

        self._enable_ai()
        setting = _setting(self.workspace.id)
        # The provider config, not ai_model: an AI_MODEL in the environment
        # outranks the setting, and the config is what an administrator saves.
        setting.ai_provider_config = {'openai': {'model': 'gpt-3.5-turbo'}}
        setting.save()
        item = self._attach('dashboard.png', self._png())
        captured = {}
        response = self._chat({'message': 'What does this show?', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        # No picture block anywhere: this model never gets one.
        self.assertNotIn('image_url', json.dumps(captured['body']))
        self.assertIsInstance(captured['body']['messages'][-1]['content'], str)

    def test_a_format_no_provider_takes_as_a_picture_keeps_the_text_path(self):
        from PIL import Image

        self._enable_ai()
        buffer = io.BytesIO()
        Image.new('RGB', (40, 24), 'white').save(buffer, format='BMP')
        item = self._attach('scan.bmp', buffer.getvalue())
        captured = {}
        response = self._chat({'message': 'What does this show?', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('image_url', json.dumps(captured['body']))

    def test_an_oversized_image_is_not_sent_as_a_picture(self):
        self._enable_ai()
        item = self._attach('huge.png', self._png(size=(400, 400)))
        captured = {}
        with mock.patch('tasks.document_text.VISION_MAX_BYTES', 100):
            response = self._chat({'message': 'What does this show?', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('image_url', json.dumps(captured['body']))

    def test_a_model_that_refuses_the_image_is_asked_again_without_it(self):
        from urllib.error import HTTPError

        self._enable_ai()
        item = self._attach('dashboard.png', self._png())
        captured = {}
        attempts = []

        class _Response:
            def read(self):
                return json.dumps({'choices': [{'message': {'content': 'Asked without it.'}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            body = json.loads(request.data.decode())
            captured['body'] = body
            attempts.append(json.dumps(body).count('image_url'))
            if len(attempts) == 1:
                raise HTTPError(request.full_url, 400, 'Bad Request', None, None)
            return _Response()

        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', fake_urlopen):
            with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test-key'}):
                response = self.client.post(
                    reverse('workspace-ai-chat', args=[self.workspace.id]),
                    data=json.dumps({'message': 'What does this show?', 'file_id': item.id}),
                    content_type='application/json',
                )

        # The turn survives: the picture is dropped, and the user is told why.
        # Two occurrences on the first attempt, because the block names the type
        # and holds the key; the second asks with no picture at all.
        self.assertEqual(attempts, [2, 0])
        self.assertFalse(response.json()['document']['ok'])
        self.assertIn('could not read the image', response.json()['document']['reason'])

    def test_model_reads_images_matches_what_each_provider_takes(self):
        from .workspace_tools import model_reads_images

        self.assertTrue(model_reads_images('deepseek', 'deepseek-flash'))
        self.assertTrue(model_reads_images('deepseek', 'deepseek-v4-flash'))
        self.assertTrue(model_reads_images('openai', 'gpt-4o-mini'))
        self.assertTrue(model_reads_images('claude', 'claude-3-5-haiku-latest'))
        # The default Kimi model is text-only, so it keeps reading images as text.
        self.assertFalse(model_reads_images('kimi', 'moonshot-v1-8k'))
        self.assertFalse(model_reads_images('deepseek', 'deepseek-chat'))
        self.assertFalse(model_reads_images('openai', 'gpt-3.5-turbo'))

    def test_a_file_from_another_workspace_is_never_read(self):
        self._enable_ai()
        item = self._attach('secret.txt', b'The acquisition price is confidential.', workspace=self.other_workspace)
        captured = {}
        response = self._chat({'message': 'Read this', 'file_id': item.id}, captured)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['document']['ok'])
        self.assertNotIn('acquisition price', captured['body']['messages'][0]['content'])

    def test_an_unknown_attachment_id_is_reported_rather_than_ignored(self):
        self._enable_ai()
        captured = {}
        response = self._chat({'message': 'Read this', 'file_id': 999999}, captured)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['document']['ok'])
        self.assertIn('not in this workspace', response.json()['document']['reason'])

    def test_the_upload_endpoint_feeds_the_next_turn(self):
        # The paperclip flow end to end: upload through the files API, then ask
        # about the id it returned.
        self._enable_ai()
        upload = self.client.post(
            reverse('workspace-file-list', args=[self.workspace.id]),
            {'file': SimpleUploadedFile('report.pdf', minimal_pdf_bytes())},
        )
        self.assertEqual(upload.status_code, 201)
        file_id = upload.json()['file']['id']
        captured = {}
        response = self._chat({'message': 'Summarise this', 'file_id': file_id}, captured)

        self.assertEqual(response.status_code, 200)
        self.assertIn('Quarterly report', captured['body']['messages'][0]['content'])


class WorkspaceDocumentCollaborationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='document-owner@example.com', email='document-owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='document-member@example.com', email='document-member@example.com', password='secure-pass-123')
        self.viewer = User.objects.create_user(username='document-viewer@example.com', email='document-viewer@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Document Workspace', slug='document-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        Membership.objects.create(workspace=self.workspace, user=self.viewer, role='member')
        self.document = WorkspaceDocument.objects.create(workspace=self.workspace, created_by=self.owner, title='Review plan', kind='presentation', content={'slides': [{'title': 'Start', 'body': ''}]})
        self.detail_url = reverse('workspace-document-detail', args=[self.workspace.id, self.document.id])
        self.share_url = reverse('workspace-document-share-list', args=[self.workspace.id, self.document.id])
        self.comment_url = reverse('workspace-document-comment-list', args=[self.workspace.id, self.document.id])

    def test_unshared_member_has_read_only_access(self):
        self.client.force_login(self.member)
        listing = self.client.get(reverse('workspace-document-list', args=[self.workspace.id]))
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()['documents'][0]['permission'], 'view')
        update = self.client.patch(self.detail_url, data=json.dumps({'title': 'Changed'}), content_type='application/json')
        self.assertEqual(update.status_code, 403)
        comment = self.client.post(self.comment_url, data=json.dumps({'body': 'Not allowed'}), content_type='application/json')
        self.assertEqual(comment.status_code, 403)

    def test_comment_share_allows_comment_but_not_edit(self):
        WorkspaceDocumentShare.objects.create(document=self.document, user=self.member, shared_by=self.owner, permission='comment')
        self.client.force_login(self.member)
        comment = self.client.post(self.comment_url, data=json.dumps({'body': 'Please revise slide two.', 'anchor': {'slide': 2}}), content_type='application/json')
        self.assertEqual(comment.status_code, 201)
        self.assertEqual(comment.json()['comment']['anchor'], {'slide': 2})
        update = self.client.patch(self.detail_url, data=json.dumps({'title': 'Changed'}), content_type='application/json')
        self.assertEqual(update.status_code, 403)

    def test_edit_share_creates_revision_and_allows_update(self):
        WorkspaceDocumentShare.objects.create(document=self.document, user=self.member, shared_by=self.owner, permission='edit')
        self.client.force_login(self.member)
        updated_content = {'slides': [{'title': 'Updated', 'body': '<p>Body</p>'}]}
        response = self.client.patch(self.detail_url, data=json.dumps({'content': updated_content}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['document']['permission'], 'edit')
        revision = WorkspaceDocumentRevision.objects.get(document=self.document)
        self.assertEqual(revision.content, {'slides': [{'title': 'Start', 'body': ''}]})

    def test_presentation_layout_and_rich_tables_save(self):
        WorkspaceDocumentShare.objects.create(document=self.document, user=self.member, shared_by=self.owner, permission='edit')
        self.client.force_login(self.member)
        updated_content = {'slides': [{'title': 'Updated', 'body': '<table><tbody><tr><td>Cell</td></tr></tbody></table>', 'layout': {'title': {'x': 8, 'y': 6, 'width': 80, 'height': 20}, 'body': {'x': 8, 'y': 30, 'width': 80, 'height': 60}}}]}
        response = self.client.patch(self.detail_url, data=json.dumps({'content': updated_content}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.document.refresh_from_db()
        self.assertEqual(self.document.content, updated_content)

    def test_unrelated_member_cannot_resolve_another_members_comment(self):
        comment = WorkspaceDocumentComment.objects.create(document=self.document, author=self.member, body='Review this.')
        self.client.force_login(self.viewer)
        url = reverse('workspace-document-comment-detail', args=[self.workspace.id, self.document.id, comment.id])
        response = self.client.patch(url, data=json.dumps({'resolved': True}), content_type='application/json')
        self.assertEqual(response.status_code, 403)


class WorkspaceDocumentHardeningTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='hardening-owner@example.com', email='hardening-owner@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Hardening Workspace', slug='hardening-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        self.document = WorkspaceDocument.objects.create(workspace=self.workspace, created_by=self.owner, title='Notes', kind='document', content={'html': '<p>start</p>', 'text': 'start'})
        self.detail_url = reverse('workspace-document-detail', args=[self.workspace.id, self.document.id])
        self.client.force_login(self.owner)

    def _patch(self, payload):
        return self.client.patch(self.detail_url, data=json.dumps(payload), content_type='application/json')

    def test_script_and_javascript_urls_are_stripped_on_save(self):
        response = self._patch({'content': {'html': '<p onclick="steal()">hi</p><script>alert(1)</script><a href="javascript:alert(1)">x</a>'}})
        self.assertEqual(response.status_code, 200)
        self.document.refresh_from_db()
        stored = self.document.content['html']
        self.assertNotIn('script', stored)
        self.assertNotIn('javascript:', stored)
        self.assertNotIn('onclick', stored)
        self.assertIn('hi', stored)

    def test_safe_markup_survives_save(self):
        response = self._patch({'content': {'html': '<p style="color:red"><strong>keep</strong> <a href="https://example.com">link</a></p>'}})
        self.assertEqual(response.status_code, 200)
        stored = response.json()['document']['content']['html']
        self.assertIn('<strong>keep</strong>', stored)
        self.assertIn('href="https://example.com"', stored)
        self.assertIn('rel="noopener noreferrer"', stored)

    def test_stale_base_updated_at_is_rejected(self):
        stale = self.document.updated_at.isoformat()
        self.assertEqual(self._patch({'content': {'html': '<p>first</p>'}, 'base_updated_at': stale}).status_code, 200)
        conflict = self._patch({'content': {'html': '<p>second</p>'}, 'base_updated_at': stale})
        self.assertEqual(conflict.status_code, 409)
        self.document.refresh_from_db()
        self.assertIn('first', self.document.content['html'])

    def test_rapid_autosaves_collapse_into_one_revision(self):
        for index in range(5):
            self.assertEqual(self._patch({'content': {'html': f'<p>edit {index}</p>'}}).status_code, 200)
        self.assertEqual(self.document.revisions.count(), 1)

    def test_revision_can_be_listed_and_restored(self):
        self._patch({'content': {'html': '<p>changed</p>'}})
        listing = self.client.get(reverse('workspace-document-revision-list', args=[self.workspace.id, self.document.id]))
        self.assertEqual(listing.status_code, 200)
        revisions = listing.json()['revisions']
        self.assertEqual(len(revisions), 1)
        restore = self.client.post(reverse('workspace-document-revision-restore', args=[self.workspace.id, self.document.id, revisions[0]['id']]))
        self.assertEqual(restore.status_code, 200)
        self.document.refresh_from_db()
        self.assertIn('start', self.document.content['html'])

    def test_spreadsheet_cell_styles_keep_only_known_properties(self):
        sheet = WorkspaceDocument.objects.create(
            workspace=self.workspace, created_by=self.owner, title='Budget', kind='spreadsheet',
            content={'sheets': [{'name': 'Sheet 1', 'rows': [['1']]}]})
        url = reverse('workspace-document-detail', args=[self.workspace.id, sheet.id])
        payload = {'content': {'sheets': [{
            'name': 'Sheet 1',
            'rows': [['1', '=SUM(A1:A1)']],
            'cell_styles': {'0:0': {'fontWeight': 'bold', 'backgroundImage': 'url(https://tracker.example/pixel.png)', 'color': 'expression(alert(1))'}},
        }]}}
        response = self.client.patch(url, data=json.dumps(payload), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        sheet.refresh_from_db()
        stored = sheet.content['sheets'][0]
        self.assertEqual(stored['cell_styles']['0:0'], {'fontWeight': 'bold'})
        self.assertEqual(stored['rows'], [['1', '=SUM(A1:A1)']])


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class WorkspaceFileUploadTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='upload-owner@example.com', email='upload-owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='upload-member@example.com', email='upload-member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Upload Workspace', slug='upload-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.list_url = reverse('workspace-file-list', args=[self.workspace.id])

    def test_disallowed_extension_is_rejected(self):
        self.client.force_login(self.owner)
        response = self.client.post(self.list_url, {'file': SimpleUploadedFile('payload.exe', b'MZ', content_type='text/plain')})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(WorkspaceFile.objects.count(), 0)

    def test_oversized_file_is_rejected(self):
        self.client.force_login(self.owner)
        oversized = SimpleUploadedFile('big.txt', b'x' * 32, content_type='text/plain')
        with mock.patch('tasks.workspace_tools.UPLOAD_MAX_BYTES', 16):
            response = self.client.post(self.list_url, {'file': oversized})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(WorkspaceFile.objects.count(), 0)

    def test_upload_url_never_exposes_public_cloudinary_link(self):
        self.client.force_login(self.owner)
        response = self.client.post(self.list_url, {'file': SimpleUploadedFile('notes.txt', b'hello', content_type='text/plain')})
        self.assertEqual(response.status_code, 201)
        item = WorkspaceFile.objects.get()
        item.cloudinary_url = 'https://res.cloudinary.com/demo/raw/upload/leak.txt'
        item.save(update_fields=['cloudinary_url'])
        self.assertNotIn('cloudinary', item.as_dict()['url'])
        self.assertIn(f'/api/workspace-files/{item.id}/download/', item.as_dict()['url'])

    def test_only_uploader_or_leader_can_delete(self):
        self.client.force_login(self.owner)
        self.client.post(self.list_url, {'file': SimpleUploadedFile('notes.txt', b'hello', content_type='text/plain')})
        item = WorkspaceFile.objects.get()
        detail_url = reverse('workspace-file-detail', args=[self.workspace.id, item.id])
        self.client.force_login(self.member)
        self.assertEqual(self.client.delete(detail_url).status_code, 403)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.delete(detail_url).status_code, 200)
        self.assertEqual(WorkspaceFile.objects.count(), 0)


class WorkspaceLifecycleApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='life-owner@example.com', email='life-owner@example.com', password='secure-pass-123')
        self.manager = User.objects.create_user(username='life-manager@example.com', email='life-manager@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='life-member@example.com', email='life-member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Lifecycle Co', slug='lifecycle-co')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')

    def test_owner_cannot_leave_but_member_can(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse('workspace-leave', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Membership.objects.filter(workspace=self.workspace, user=self.owner).exists())

        self.client.force_login(self.member)
        response = self.client.post(reverse('workspace-leave', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Membership.objects.filter(workspace=self.workspace, user=self.member).exists())

    def test_leaving_default_workspace_falls_back_without_losing_other_memberships(self):
        other_workspace = Workspace.objects.create(name='Personal', slug='personal-ws')
        Membership.objects.create(workspace=other_workspace, user=self.member, role='owner')
        profile, _ = UserProfile.objects.get_or_create(user=self.member)
        profile.default_workspace = self.workspace
        profile.save(update_fields=['default_workspace'])

        self.client.force_login(self.member)
        response = self.client.post(reverse('workspace-leave', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)

        # The membership in `other_workspace` must still exist - leaving one
        # workspace must never touch unrelated memberships.
        self.assertTrue(Membership.objects.filter(workspace=other_workspace, user=self.member).exists())
        profile.refresh_from_db()
        self.assertEqual(profile.default_workspace_id, other_workspace.id)

    def test_only_owner_can_archive_and_restore(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.post(reverse('workspace-archive', args=[self.workspace.id])).status_code, 403)

        self.client.force_login(self.owner)
        response = self.client.post(reverse('workspace-archive', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        self.workspace.refresh_from_db()
        self.assertEqual(self.workspace.status, 'archived')

        response = self.client.post(reverse('workspace-restore', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        self.workspace.refresh_from_db()
        self.assertEqual(self.workspace.status, 'active')

    def test_archived_workspace_cannot_be_default_or_receive_invitations(self):
        profile, _ = UserProfile.objects.get_or_create(user=self.owner)
        profile.default_workspace = self.workspace
        profile.save(update_fields=['default_workspace'])
        self.client.force_login(self.owner)
        self.client.post(reverse('workspace-archive', args=[self.workspace.id]))

        response = self.client.get(reverse('auth-me'))
        self.assertIsNone(response.json()['user']['default_workspace_id'])

        response = self.client.patch(reverse('auth-me-profile'), data=json.dumps({'default_workspace_id': self.workspace.id}), content_type='application/json')
        self.assertEqual(response.status_code, 400)

        response = self.client.post(reverse('invitation-list', args=[self.workspace.id]), data=json.dumps({'email': 'new@example.com', 'role': 'member'}), content_type='application/json')
        self.assertEqual(response.status_code, 409)

    def test_delete_requires_archive_first_and_is_owner_only(self):
        self.client.force_login(self.owner)
        response = self.client.delete(reverse('workspace-delete', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 409)
        self.assertTrue(Workspace.objects.filter(id=self.workspace.id).exists())

        self.client.post(reverse('workspace-archive', args=[self.workspace.id]))
        self.client.force_login(self.manager)
        self.assertEqual(self.client.delete(reverse('workspace-delete', args=[self.workspace.id])).status_code, 403)

        self.client.force_login(self.owner)
        response = self.client.delete(reverse('workspace-delete', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Workspace.objects.filter(id=self.workspace.id).exists())


class GranularPermissionApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='perm-owner@example.com', email='perm-owner@example.com', password='secure-pass-123')
        self.manager = User.objects.create_user(username='perm-manager@example.com', email='perm-manager@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='perm-member@example.com', email='perm-member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Grants Co', slug='grants-co')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')

    def test_manager_default_permissions_match_prior_leader_behaviour(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse('project-list', args=[self.workspace.id]), data=json.dumps({'name': 'Rollout'}), content_type='application/json')
        self.assertEqual(response.status_code, 201)

    def test_owner_can_revoke_a_specific_manager_permission(self):
        manager_membership = Membership.objects.get(workspace=self.workspace, user=self.manager)
        allowed = sorted(set(manager_membership.effective_permissions()) - {'create_projects'})
        self.client.force_login(self.owner)
        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, self.manager.id]),
            data=json.dumps({'permissions': allowed}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('create_projects', response.json()['member']['permissions'])

        self.client.force_login(self.manager)
        response = self.client.post(reverse('project-list', args=[self.workspace.id]), data=json.dumps({'name': 'Blocked'}), content_type='application/json')
        self.assertEqual(response.status_code, 403)
        # An untouched permission (create_tasks) must still work - revoking one
        # grant must not silently wipe every other grant on the membership.
        response = self.client.post(reverse('workspace-task-list', args=[self.workspace.id]), data=json.dumps({'title': 'Still allowed'}), content_type='application/json')
        self.assertEqual(response.status_code, 201)

    def test_member_permissions_cannot_be_customised(self):
        self.client.force_login(self.owner)
        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, self.member.id]),
            data=json.dumps({'permissions': ['create_tasks']}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)

    def test_member_without_edit_team_tasks_cannot_edit_others_tasks(self):
        task = Task.objects.create(workspace=self.workspace, code='GRA-1', title='Owner task', assignee=self.owner, bucket='Backlog', position=0)
        self.client.force_login(self.member)
        response = self.client.patch(reverse('task-detail', args=[task.id]), data=json.dumps({'status': 'in_progress'}), content_type='application/json')
        self.assertEqual(response.status_code, 403)

    def test_member_view_reports_stays_available_by_default(self):
        self.client.force_login(self.member)
        response = self.client.get(reverse('report-summary', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)


class WorkspaceAiSettingsPersistenceTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='ai-persist-owner@example.com', email='ai-persist-owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='ai-persist-member@example.com', email='ai-persist-member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='AI Persist Co', slug='ai-persist-co')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.url = reverse('workspace-ai-settings', args=[self.workspace.id])
        blank_keys = {name: '' for name in ('OPENAI_API_KEY', 'AI_API_KEY', 'ANTHROPIC_API_KEY', 'KIMI_API_KEY', 'DEEPSEEK_API_KEY')}
        environment = mock.patch.dict('os.environ', blank_keys)
        environment.start()
        self.addCleanup(environment.stop)

    def patch(self, payload):
        return self.client.patch(self.url, data=json.dumps(payload), content_type='application/json')

    def test_member_access_toggle_survives_reload_and_response_is_authoritative(self):
        self.client.force_login(self.owner)
        response = self.patch({'ai_enabled': True, 'ai_user_ids': [self.member.id], 'ai_enabled_providers': []})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['settings']['ai_user_ids'], [self.member.id])

        reread = self.client.get(self.url)
        self.assertEqual(reread.json()['settings']['ai_user_ids'], [self.member.id])
        self.assertEqual(WorkspaceSetting.objects.get(workspace=self.workspace).ai_user_ids, [self.member.id])

    def test_rejected_provider_change_does_not_silently_drop_member_access(self):
        setting = WorkspaceSetting.objects.get_or_create(workspace=self.workspace)[0]
        setting.ai_user_ids = [self.member.id]
        setting.save(update_fields=['ai_user_ids'])
        self.client.force_login(self.owner)
        # Enabling a provider with no API key on file must fail cleanly and
        # must not touch ai_user_ids, even though both fields are in the payload.
        response = self.patch({'ai_user_ids': [], 'ai_enabled_providers': ['openai']})
        self.assertEqual(response.status_code, 400)
        setting.refresh_from_db()
        self.assertEqual(setting.ai_user_ids, [self.member.id])

    def test_member_cannot_manage_ai_settings(self):
        self.client.force_login(self.member)
        response = self.patch({'ai_user_ids': [self.member.id]})
        self.assertEqual(response.status_code, 403)


class ManagerOversightTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.manager = User.objects.create_user(username='manager@example.com', email='manager@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')

    def _login(self, user):
        self.client.force_login(user)

    def _create_task_as(self, user, title):
        self._login(user)
        return self.client.post(
            reverse('task-list'),
            data=json.dumps({'title': title}),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )

    def test_manager_activity_notified_on_member_task_create(self):
        response = self._create_task_as(self.member, 'Member task')
        self.assertEqual(response.status_code, 201)
        task_id = response.json()['task']['id']

        notifications = WorkspaceNotification.objects.filter(workspace=self.workspace, kind='manager_activity')
        recipients = set(notifications.values_list('recipient_id', flat=True))
        self.assertIn(self.owner.id, recipients)
        self.assertIn(self.manager.id, recipients)
        self.assertNotIn(self.member.id, recipients)

        manager_notification = notifications.filter(recipient=self.manager).first()
        self.assertIsNotNone(manager_notification)
        self.assertIn('created task', manager_notification.title)
        self.assertIn('Member task', manager_notification.title)
        self.assertEqual(manager_notification.body, self.workspace.name)
        self.assertEqual(manager_notification.target_type, 'task')
        self.assertEqual(manager_notification.group_key, f'task:{task_id}')

    def test_manager_activity_excludes_the_actor(self):
        response = self._create_task_as(self.manager, 'Manager task')
        self.assertEqual(response.status_code, 201)
        recipients = set(WorkspaceNotification.objects.filter(workspace=self.workspace, kind='manager_activity').values_list('recipient_id', flat=True))
        self.assertIn(self.owner.id, recipients)
        self.assertNotIn(self.manager.id, recipients)

    def test_manager_activity_preference_gate(self):
        NotificationPreference.objects.update_or_create(
            workspace=self.workspace, user=self.manager, defaults={'manager_activity': False},
        )
        response = self._create_task_as(self.member, 'Another task')
        self.assertEqual(response.status_code, 201)
        self.assertFalse(WorkspaceNotification.objects.filter(workspace=self.workspace, kind='manager_activity', recipient=self.manager).exists())
        self.assertTrue(WorkspaceNotification.objects.filter(workspace=self.workspace, kind='manager_activity', recipient=self.owner).exists())

    def test_notify_managers_dedupes_repeated_delivery(self):
        from .views import notify_managers
        notify_managers(self.workspace.id, self.member, 'created task', 'Task A', target_type='task', target_id=1, dedup_key='created_task:1')
        notify_managers(self.workspace.id, self.member, 'created task', 'Task A', target_type='task', target_id=1, dedup_key='created_task:1')
        self.assertEqual(WorkspaceNotification.objects.filter(workspace=self.workspace, kind='manager_activity', recipient=self.manager).count(), 1)

    def test_immediate_controls_push_delivery(self):
        from .views import notify_managers
        with mock.patch('tasks.views.send_push_to_user') as push:
            notify_managers(self.workspace.id, self.member, 'updated task', 'Task A', target_type='task', target_id=1, immediate=False)
            self.assertEqual(push.call_count, 0)
            notify_managers(self.workspace.id, self.member, 'deleted task', 'Task B', target_type='task', target_id=2, immediate=True)
            self.assertEqual(push.call_count, 2)  # owner + manager

    def test_member_list_leader_only_shift_status(self):
        shift = WorkShift.objects.create(
            workspace=self.workspace, user=self.member,
            date=timezone.localdate(), started_at=timezone.now() - timedelta(hours=1),
        )
        self._login(self.manager)
        response = self.client.get(reverse('member-list', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        member_entry = next(item for item in response.json()['members'] if item['id'] == self.member.id)
        self.assertTrue(member_entry['clocked_in'])
        self.assertFalse(member_entry['on_break'])
        self.assertEqual(member_entry['clock_in_at'], shift.started_at.isoformat())

        self._login(self.member)
        response = self.client.get(reverse('member-list', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        member_entry = next(item for item in response.json()['members'] if item['id'] == self.member.id)
        self.assertNotIn('clocked_in', member_entry)
        self.assertNotIn('on_break', member_entry)
        self.assertNotIn('clock_in_at', member_entry)


class AuditRemediationApiTests(TestCase):
    """Regression coverage for the audit remediation batch: the missing method
    guard on the AI settings view, non integer id query params that used to
    raise ValueError and 500, and a manager being able to promote a regular
    member to manager."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.manager = User.objects.create_user(username='manager@example.com', email='manager@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.manager, role='manager')
        self.membership = Membership.objects.create(workspace=self.workspace, user=self.member, role='member')

    def _login(self, user):
        self.client.login(username=user.email, password='secure-pass-123')

    def test_ai_settings_rejects_unsupported_methods(self):
        self._login(self.owner)
        url = reverse('workspace-ai-settings', args=[self.workspace.id])
        for method in ('put', 'delete'):
            response = getattr(self.client, method)(url, data=json.dumps({}), content_type='application/json')
            self.assertEqual(response.status_code, 405)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_non_integer_id_filters_return_400_not_500(self):
        self._login(self.owner)
        urls = [
            reverse('risk-issue-list', args=[self.workspace.id]) + '?project_id=abc',
            reverse('plan-bucket-list', args=[self.workspace.id]) + '?project_id=abc',
            reverse('plan-bucket-list', args=[self.workspace.id]) + '?workstream_id=abc',
            reverse('lookup-value-list', args=[self.workspace.id]) + '?project_id=abc',
        ]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 400)

    def test_integer_id_filters_still_return_data(self):
        self._login(self.owner)
        project = Project.objects.create(workspace=self.workspace, name='Launch')
        RiskIssue.objects.create(workspace=self.workspace, kind='risk', title='Slip', project=project)
        LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Ops', project=project)
        self.assertEqual(self.client.get(reverse('risk-issue-list', args=[self.workspace.id]) + f'?project_id={project.id}').status_code, 200)
        self.assertEqual(self.client.get(reverse('plan-bucket-list', args=[self.workspace.id]) + f'?project_id={project.id}').status_code, 200)
        self.assertEqual(self.client.get(reverse('lookup-value-list', args=[self.workspace.id]) + f'?project_id={project.id}').status_code, 200)

    def test_manager_cannot_promote_a_member_to_manager(self):
        self._login(self.manager)
        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, self.member.id]),
            data=json.dumps({'role': 'manager'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)
        self.membership.refresh_from_db()
        self.assertEqual(self.membership.role, 'member')

    def test_manager_can_still_edit_a_regular_member(self):
        self._login(self.manager)
        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, self.member.id]),
            data=json.dumps({'role': 'member'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)

    def test_owner_can_promote_a_member_to_manager(self):
        self._login(self.owner)
        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, self.member.id]),
            data=json.dumps({'role': 'manager'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.membership.refresh_from_db()
        self.assertEqual(self.membership.role, 'manager')


class MultiAssigneeTests(TestCase):
    """A task can have several assignees. Position 0 is the primary, and
    ``Task.assignee`` mirrors it so the single-owner readers keep working."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.first = User.objects.create_user(username='first@example.com', email='first@example.com', password='secure-pass-123')
        self.second = User.objects.create_user(username='second@example.com', email='second@example.com', password='secure-pass-123')
        self.outsider = User.objects.create_user(username='outsider@example.com', email='outsider@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.first, role='member')
        Membership.objects.create(workspace=self.workspace, user=self.second, role='member')
        self.client.login(username='owner@example.com', password='secure-pass-123')

    def _create(self, payload):
        return self.client.post(
            reverse('task-list'),
            data=json.dumps(payload),
            content_type='application/json',
            HTTP_X_WORKSPACE_ID=str(self.workspace.id),
        )

    def _shared_task(self, **kwargs):
        task = Task.objects.create(workspace=self.workspace, title='Prepare brief', assignee=self.first, **kwargs)
        TaskAssignee.objects.create(task=task, user=self.first, position=0)
        TaskAssignee.objects.create(task=task, user=self.second, position=1)
        return task

    def test_create_accepts_several_assignees_and_keeps_the_first_as_primary(self):
        response = self._create({'title': 'Prepare brief', 'assignee_ids': [self.second.id, self.first.id]})

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['task']['assignee_ids'], [self.second.id, self.first.id])
        self.assertEqual(
            list(Task.objects.get().assignee_links.values_list('user_id', 'position')),
            [(self.second.id, 0), (self.first.id, 1)],
        )
        self.assertEqual(Task.objects.get().assignee, self.second)

    def test_assignee_id_alone_still_produces_a_one_element_set(self):
        response = self._create({'title': 'Prepare brief', 'assignee_id': self.first.id})

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['task']['assignee_ids'], [self.first.id])
        self.assertEqual(Task.objects.get().assignee, self.first)

    def test_a_non_member_assignee_is_rejected_without_creating_the_task(self):
        response = self._create({'title': 'Prepare brief', 'assignee_ids': [self.first.id, self.outsider.id]})

        self.assertEqual(response.status_code, 404)
        self.assertFalse(Task.objects.exists())

    def test_every_assignee_can_edit_the_task(self):
        task = self._shared_task()
        self.client.logout()
        self.client.login(username='second@example.com', password='secure-pass-123')

        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'progress_percent': 40}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.progress_percent, 40)

    def test_the_owner_filter_matches_any_assignee_not_just_the_primary(self):
        task = self._shared_task()

        response = self.client.get(f"{reverse('task-list')}?owner={self.second.id}", HTTP_X_WORKSPACE_ID=str(self.workspace.id))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['tasks']], [task.id])

    def test_patch_replaces_the_set_and_notifies_only_the_newcomer(self):
        task = Task.objects.create(workspace=self.workspace, title='Prepare brief', assignee=self.first)
        TaskAssignee.objects.create(task=task, user=self.first, position=0)

        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'assignee_ids': [self.first.id, self.second.id]}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['task']['assignee_ids'], [self.first.id, self.second.id])
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.second, kind='task_assigned').count(), 1)
        self.assertEqual(WorkspaceNotification.objects.filter(recipient=self.first, kind='task_assigned').count(), 0)

    def test_patch_moves_the_primary_when_the_order_changes(self):
        task = self._shared_task()

        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'assignee_ids': [self.second.id, self.first.id]}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['task']['assignee_ids'], [self.second.id, self.first.id])
        task.refresh_from_db()
        self.assertEqual(task.assignee, self.second)

    def test_clearing_the_assignees_also_clears_the_primary(self):
        task = self._shared_task()

        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'assignee_ids': []}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['task']['assignee_ids'], [])
        task.refresh_from_db()
        self.assertIsNone(task.assignee)

    def test_recurrence_carries_every_assignee_forward(self):
        task = self._shared_task(recurrence='weekly')

        response = self.client.patch(
            reverse('task-detail', args=[task.id]),
            data=json.dumps({'status': 'done'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        next_task = Task.objects.exclude(id=task.id).get()
        self.assertEqual([user.id for user in next_task.assignee_users()], [self.first.id, self.second.id])

    def test_automation_reminds_every_assignee(self):
        overdue = timezone.localdate() - timedelta(days=1)
        self._shared_task(due_date=overdue, status='in_progress')

        run_workspace_automation(self.workspace.id)

        recipients = set(WorkspaceNotification.objects.filter(kind='overdue_reminder').values_list('recipient_id', flat=True))
        self.assertEqual(recipients, {self.first.id, self.second.id})


class PlanBucketListScopeTests(TestCase):
    """The unscoped bucket list is what the client fetches once and narrows
    itself, so it has to be complete. Regression: workspace creation still
    makes a workspace-wide Backlog bucket with no project or workstream, and
    the unscoped branch used to filter those out, so a fresh workspace
    reported no buckets and the Planner board rendered empty."""

    def setUp(self):
        self.user = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.user, role='owner')
        self.client.login(username='owner@example.com', password='secure-pass-123')

    def test_unscoped_list_includes_the_workspace_wide_backlog(self):
        PlanBucket.objects.create(workspace=self.workspace, name='Backlog', position=0)
        response = self.client.get(reverse('plan-bucket-list', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([bucket['name'] for bucket in response.json()['buckets']], ['Backlog'])

    def test_unscoped_list_returns_scoped_buckets_too(self):
        project = Project.objects.create(workspace=self.workspace, name='Atlas')
        workstream = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Ops')
        PlanBucket.objects.create(workspace=self.workspace, name='Backlog', position=0)
        PlanBucket.objects.create(workspace=self.workspace, project=project, name='Sprint', position=0)
        PlanBucket.objects.create(workspace=self.workspace, workstream=workstream, name='Rota', position=0)
        response = self.client.get(reverse('plan-bucket-list', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sorted(bucket['name'] for bucket in response.json()['buckets']), ['Backlog', 'Rota', 'Sprint'])

    def test_scoped_list_still_narrows(self):
        project = Project.objects.create(workspace=self.workspace, name='Atlas')
        other = Project.objects.create(workspace=self.workspace, name='Borealis')
        PlanBucket.objects.create(workspace=self.workspace, name='Backlog', position=0)
        PlanBucket.objects.create(workspace=self.workspace, project=project, name='Sprint', position=0)
        PlanBucket.objects.create(workspace=self.workspace, project=other, name='Intake', position=0)
        response = self.client.get(reverse('plan-bucket-list', args=[self.workspace.id]) + f'?project_id={project.id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual([bucket['name'] for bucket in response.json()['buckets']], ['Sprint'])


class DocumentNotificationTests(TestCase):
    """Document collaboration used to be silent: sharing a document told the
    recipient nothing, and a comment only reached people named in the text, so
    the document owner and everyone else in the thread never heard about a
    reply. These cover the notification fan out and the guard against a
    recipient being told twice about the same comment."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        self.other = User.objects.create_user(username='other@example.com', email='other@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        Membership.objects.create(workspace=self.workspace, user=self.other, role='member')
        self.document = WorkspaceDocument.objects.create(workspace=self.workspace, title='Launch Brief', created_by=self.owner)

    def _login(self, user):
        self.client.login(username=user.email, password='secure-pass-123')

    def _share(self, permission='view'):
        self._login(self.owner)
        return self.client.post(
            reverse('workspace-document-share-list', args=[self.workspace.id, self.document.id]),
            data=json.dumps({'user_id': self.member.id, 'permission': permission}),
            content_type='application/json',
        )

    def _comment(self, user, body):
        self._login(user)
        return self.client.post(
            reverse('workspace-document-comment-list', args=[self.workspace.id, self.document.id]),
            data=json.dumps({'body': body}),
            content_type='application/json',
        )

    def _grant_comment_access(self):
        """A member with no share is view only, so commenting tests need the
        share in place first. The shares themselves notify, so clear those to
        keep each assertion about the comment fan out alone."""
        WorkspaceDocumentShare.objects.create(document=self.document, user=self.member, permission='comment', shared_by=self.owner)
        WorkspaceDocumentShare.objects.create(document=self.document, user=self.other, permission='comment', shared_by=self.owner)
        WorkspaceNotification.objects.all().delete()

    def _kinds_for(self, user):
        return list(WorkspaceNotification.objects.filter(workspace=self.workspace, recipient=user).values_list('kind', flat=True))

    def test_sharing_a_document_notifies_the_recipient(self):
        response = self._share('comment')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self._kinds_for(self.member), ['document_shared'])
        notification = WorkspaceNotification.objects.get(workspace=self.workspace, recipient=self.member)
        self.assertIn('Launch Brief', notification.title)
        self.assertEqual(notification.target_type, 'document')
        self.assertEqual(str(notification.target_id), str(self.document.id))

    def test_re_sharing_the_same_permission_does_not_notify_again(self):
        self._share('view')
        self._share('view')
        self.assertEqual(self._kinds_for(self.member), ['document_shared'])

    def test_changing_a_permission_notifies_again(self):
        self._share('view')
        self._share('edit')
        self.assertEqual(self._kinds_for(self.member), ['document_shared', 'document_shared'])

    def test_sharing_with_yourself_does_not_notify(self):
        self._login(self.owner)
        response = self.client.post(
            reverse('workspace-document-share-list', args=[self.workspace.id, self.document.id]),
            data=json.dumps({'user_id': self.owner.id, 'permission': 'edit'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self._kinds_for(self.owner), [])

    def test_a_comment_notifies_the_document_owner(self):
        self._grant_comment_access()
        response = self._comment(self.member, 'Ready for review.')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self._kinds_for(self.owner), ['document_comment'])

    def test_a_reply_notifies_the_earlier_commenter_and_the_owner(self):
        self._grant_comment_access()
        self._comment(self.member, 'First pass done.')
        self._comment(self.other, 'Second pass done.')
        WorkspaceNotification.objects.all().delete()
        self._comment(self.owner, 'Thanks both.')
        self.assertEqual(self._kinds_for(self.member), ['document_comment'])
        self.assertEqual(self._kinds_for(self.other), ['document_comment'])
        self.assertEqual(self._kinds_for(self.owner), [])

    def test_a_comment_does_not_double_notify_a_mentioned_owner(self):
        # The owner both owns the document and is named in the text, so the
        # reply notification already covers them and the mention is skipped.
        # One notification either way is the guarantee that matters.
        self._grant_comment_access()
        response = self._comment(self.member, '@owner please confirm the dates.')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self._kinds_for(self.owner), ['document_comment'])

    def test_a_comment_mentions_a_member_who_is_not_in_the_thread(self):
        self._grant_comment_access()
        response = self._comment(self.member, '@other can you take a look?')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self._kinds_for(self.other), ['mention'])

    def test_a_comment_does_not_notify_the_author(self):
        self._comment(self.owner, 'Opening this up.')
        self.assertEqual(self._kinds_for(self.owner), [])


class NotificationCoverageTests(TestCase):
    """Actions that changed shared state used to complete silently. These pin
    the fan out for each one: the person who needs to know is told, the person
    who did it is not told about their own action, and a push goes out straight
    away when the event is worth interrupting someone for."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.manager = User.objects.create_user(username='manager@example.com', email='manager@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        self.manager_membership = Membership.objects.create(workspace=self.workspace, user=self.manager, role='manager')
        self.member_membership = Membership.objects.create(workspace=self.workspace, user=self.member, role='member')

    def _login(self, user):
        self.client.force_login(user)

    def _kinds_for(self, user):
        return list(WorkspaceNotification.objects.filter(workspace=self.workspace, recipient=user).values_list('kind', flat=True))

    def test_role_change_notifies_the_member(self):
        self._login(self.owner)
        response = self.client.patch(
            reverse('member-detail', args=[self.workspace.id, self.member.id]),
            data=json.dumps({'role': 'manager'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._kinds_for(self.member), ['membership_change'])
        self.assertIn('manager', WorkspaceNotification.objects.get(recipient=self.member).title)

    def test_an_unchanged_role_does_not_notify(self):
        self._login(self.owner)
        self.client.patch(
            reverse('member-detail', args=[self.workspace.id, self.member.id]),
            data=json.dumps({'role': 'member', 'permissions': []}),
            content_type='application/json',
        )
        self.assertEqual(self._kinds_for(self.member), [])

    def test_member_removal_notifies_the_remaining_leaders(self):
        self._login(self.owner)
        response = self.client.delete(reverse('member-detail', args=[self.workspace.id, self.member.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._kinds_for(self.manager), ['manager_activity'])
        self.assertIn('member@example.com', WorkspaceNotification.objects.get(recipient=self.manager).title)

    def test_invitation_acceptance_notifies_the_inviter(self):
        invitee = User.objects.create_user(username='invitee@example.com', email='invitee@example.com', password='secure-pass-123')
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='invitee@example.com', role='member', invited_by=self.owner)
        self._login(invitee)
        response = self.client.post(reverse('invitation-accept', args=[invitation.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._kinds_for(self.owner), ['invitation_response'])
        self.assertIn('accepted', WorkspaceNotification.objects.get(recipient=self.owner).title)

    def test_invitation_decline_notifies_the_inviter(self):
        invitee = User.objects.create_user(username='decliner@example.com', email='decliner@example.com', password='secure-pass-123')
        invitation = WorkspaceInvitation.objects.create(workspace=self.workspace, email='decliner@example.com', role='member', invited_by=self.owner)
        self._login(invitee)
        response = self.client.post(reverse('invitation-decline', args=[invitation.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._kinds_for(self.owner), ['invitation_response'])
        self.assertIn('declined', WorkspaceNotification.objects.get(recipient=self.owner).title)

    def _create_risk(self, **extra):
        self._login(self.owner)
        payload = {'kind': 'risk', 'title': 'Supplier delay', 'severity': 'high', **extra}
        return self.client.post(reverse('risk-issue-list', args=[self.workspace.id]), data=json.dumps(payload), content_type='application/json')

    def test_creating_a_risk_with_an_owner_notifies_that_owner(self):
        response = self._create_risk(owner_id=self.member.id)
        self.assertEqual(response.status_code, 201)
        self.assertIn('risk_issue_assigned', self._kinds_for(self.member))

    def test_reassigning_a_risk_notifies_the_new_owner(self):
        record_id = self._create_risk(owner_id=self.member.id).json()['record']['id']
        WorkspaceNotification.objects.all().delete()
        self._login(self.owner)
        response = self.client.patch(
            reverse('risk-issue-detail', args=[self.workspace.id, record_id]),
            data=json.dumps({'owner_id': self.manager.id}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        # The manager is both the new owner and a team member, so they get the
        # assignment as well as the workspace update broadcast.
        self.assertIn('risk_issue_assigned', self._kinds_for(self.manager))
        self.assertEqual(self._kinds_for(self.member), ['workspace_activity'])

    def test_task_comment_pushes_to_the_assignee_straight_away(self):
        task = Task.objects.create(workspace=self.workspace, title='Prepare brief', assignee=self.member)
        NotificationPreference.objects.update_or_create(
            workspace=self.workspace, user=self.member,
            defaults={'notification_sound': False, 'notification_sound_name': 'pulse', 'notification_volume': 25},
        )
        self._login(self.owner)
        with mock.patch('tasks.views.send_push_to_user') as push:
            response = self.client.post(
                reverse('task-comment-list', args=[task.id]),
                data=json.dumps({'body': 'Please pick this up today.'}),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 201)
        push.assert_called_once()
        self.assertEqual(push.call_args.args[0], self.member)
        self.assertFalse(push.call_args.kwargs['sound'])
        self.assertEqual(push.call_args.kwargs['sound_name'], 'pulse')
        self.assertEqual(push.call_args.kwargs['volume'], 25)


class PushDeepLinkTests(TestCase):
    """A push used to carry no url, so the service worker could only open the
    app shell, and tapping a notification in an already open window just
    focused it without going anywhere. The payload now names the notification
    and its target."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='member@example.com', email='member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.client.force_login(self.owner)

    def test_push_carries_a_deep_link_to_the_target(self):
        task = Task.objects.create(workspace=self.workspace, title='Prepare brief', assignee=self.member)
        notification_id = None
        with mock.patch('tasks.views.send_push_to_user') as push:
            response = self.client.post(
                reverse('task-comment-list', args=[task.id]),
                data=json.dumps({'body': 'Please pick this up today.'}),
                content_type='application/json',
            )
            notification_id = WorkspaceNotification.objects.get(recipient=self.member, kind='task_comment').id
        self.assertEqual(response.status_code, 201)
        push.assert_called_once()
        self.assertEqual(push.call_args.args[0], self.member)
        self.assertEqual(push.call_args.kwargs['url'], f'/?notification={notification_id}&target_type=task&target_id={task.id}')
        self.assertEqual(push.call_args.kwargs['workspace_id'], self.workspace.id)

    def test_a_notification_without_a_target_still_deep_links_to_itself(self):
        notification = create_notification(self.workspace.id, self.member, 'manager_activity', 'Something happened')
        self.assertEqual(notification_deep_link(notification.id), f'/?notification={notification.id}')

    def test_notification_read_rejects_a_non_numeric_id(self):
        response = self.client.patch(
            reverse('notification-list', args=[self.workspace.id]),
            data=json.dumps({'notification_id': 'not-a-number'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 404)

    def test_notification_read_still_marks_a_real_notification(self):
        notification = create_notification(self.workspace.id, self.owner, 'manager_activity', 'Something happened')
        response = self.client.patch(
            reverse('notification-list', args=[self.workspace.id]),
            data=json.dumps({'notification_id': notification.id}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        notification.refresh_from_db()
        self.assertIsNotNone(notification.read_at)


class DocumentCommentResolutionTests(TestCase):
    """Resolving a comment is the only thing the detail endpoint changes, so it
    must be asked for explicitly. A PATCH with an empty body used to resolve the
    comment, which is the opposite of what an empty body should mean."""

    def setUp(self):
        self.owner = User.objects.create_user(username='owner@example.com', email='owner@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Northstar', slug='northstar')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        self.document = WorkspaceDocument.objects.create(workspace=self.workspace, title='Launch Brief', created_by=self.owner)
        self.comment = WorkspaceDocumentComment.objects.create(document=self.document, author=self.owner, body='Please check this.')
        self.client.login(username=self.owner.email, password='secure-pass-123')
        self.url = reverse('workspace-document-comment-detail', args=[self.workspace.id, self.document.id, self.comment.id])

    def _patch(self, payload):
        return self.client.patch(self.url, data=json.dumps(payload), content_type='application/json')

    def test_an_empty_patch_does_not_resolve_the_comment(self):
        response = self._patch({})
        self.assertEqual(response.status_code, 400)
        self.comment.refresh_from_db()
        self.assertIsNone(self.comment.resolved_at)
        self.assertIsNone(self.comment.resolved_by)

    def test_an_explicit_true_resolves_the_comment(self):
        response = self._patch({'resolved': True})
        self.assertEqual(response.status_code, 200)
        self.comment.refresh_from_db()
        self.assertIsNotNone(self.comment.resolved_at)
        self.assertEqual(self.comment.resolved_by_id, self.owner.id)

    def test_an_explicit_false_reopens_the_comment(self):
        self.comment.resolved_at = timezone.now()
        self.comment.resolved_by = self.owner
        self.comment.save()
        response = self._patch({'resolved': False})
        self.assertEqual(response.status_code, 200)
        self.comment.refresh_from_db()
        self.assertIsNone(self.comment.resolved_at)
        self.assertIsNone(self.comment.resolved_by)


class ChatMessageEditApiTests(TestCase):
    """Authors can rewrite a sent message; nobody else can."""

    def setUp(self):
        self.author = User.objects.create_user(username='edit-author@example.com', email='edit-author@example.com', password='secure-pass-123')
        self.other = User.objects.create_user(username='edit-other@example.com', email='edit-other@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Edit Workspace', slug='edit-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.author, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.other, role='member')
        self.conversation = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.author.id}:{self.other.id}')
        self.conversation.participants.add(self.author, self.other)
        self.client.force_login(self.author)

    def post_channel_message(self, text='Original channel text'):
        response = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'general', 'message': text}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        return response.json()['message']

    def post_direct_message(self, text='Original direct text'):
        response = self.client.post(
            reverse('direct-message-list', args=[self.conversation.id]),
            data=json.dumps({'message': text}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        return response.json()['message']

    def edit_channel(self, message_id, text):
        return self.client.patch(
            reverse('chat-message-detail', args=[message_id]),
            data=json.dumps({'message': text}),
            content_type='application/json',
        )

    def edit_direct(self, message_id, text):
        return self.client.patch(
            reverse('direct-message-detail', args=[message_id]),
            data=json.dumps({'message': text}),
            content_type='application/json',
        )

    def test_author_can_edit_a_channel_message_and_it_is_marked_edited(self):
        message = self.post_channel_message()
        self.assertIsNone(message['edited_at'])

        response = self.edit_channel(message['id'], 'Rewritten channel text')
        self.assertEqual(response.status_code, 200)
        updated = response.json()['message']
        self.assertEqual(updated['message'], 'Rewritten channel text')
        self.assertIsNotNone(updated['edited_at'])
        self.assertEqual(ChatMessage.objects.get(id=message['id']).message, 'Rewritten channel text')

    def test_author_can_edit_a_direct_message_and_it_is_marked_edited(self):
        message = self.post_direct_message()
        self.assertIsNone(message['edited_at'])

        response = self.edit_direct(message['id'], 'Rewritten direct text')
        self.assertEqual(response.status_code, 200)
        updated = response.json()['message']
        self.assertEqual(updated['message'], 'Rewritten direct text')
        self.assertIsNotNone(updated['edited_at'])
        self.assertEqual(DirectMessage.objects.get(id=message['id']).message, 'Rewritten direct text')

    def test_the_other_participant_sees_the_edit_and_its_marker(self):
        message = self.post_direct_message()
        self.assertEqual(self.edit_direct(message['id'], 'Rewritten direct text').status_code, 200)

        self.client.force_login(self.other)
        listed = self.client.get(reverse('direct-message-list', args=[self.conversation.id])).json()['messages']
        entry = next(item for item in listed if item['id'] == message['id'])
        self.assertEqual(entry['message'], 'Rewritten direct text')
        self.assertIsNotNone(entry['edited_at'])

    def test_a_member_cannot_edit_someone_elses_channel_message(self):
        message = self.post_channel_message()
        self.client.force_login(self.other)

        response = self.edit_channel(message['id'], 'Hijacked')
        self.assertEqual(response.status_code, 403)
        stored = ChatMessage.objects.get(id=message['id'])
        self.assertEqual(stored.message, 'Original channel text')
        self.assertIsNone(stored.edited_at)

    def test_a_participant_cannot_edit_someone_elses_direct_message(self):
        message = self.post_direct_message()
        self.client.force_login(self.other)

        response = self.edit_direct(message['id'], 'Hijacked')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(DirectMessage.objects.get(id=message['id']).message, 'Original direct text')

    def test_a_non_participant_cannot_reach_someone_elses_direct_message(self):
        message = self.post_direct_message()
        stranger = User.objects.create_user(username='edit-stranger@example.com', email='edit-stranger@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=stranger, role='member')
        self.client.force_login(stranger)

        self.assertEqual(self.edit_direct(message['id'], 'Peeking').status_code, 404)

    def test_an_empty_edit_is_rejected_and_leaves_the_message_untouched(self):
        message = self.post_channel_message()

        self.assertEqual(self.edit_channel(message['id'], '   ').status_code, 400)
        stored = ChatMessage.objects.get(id=message['id'])
        self.assertEqual(stored.message, 'Original channel text')
        self.assertIsNone(stored.edited_at)

    def test_an_over_length_edit_is_rejected(self):
        message = self.post_channel_message()

        self.assertEqual(self.edit_channel(message['id'], 'x' * 4001).status_code, 400)
        self.assertEqual(ChatMessage.objects.get(id=message['id']).message, 'Original channel text')

    def test_editing_does_not_change_attachments_or_the_author(self):
        message = self.post_channel_message()
        original_created_at = ChatMessage.objects.get(id=message['id']).created_at

        self.assertEqual(self.edit_channel(message['id'], 'Rewritten channel text').status_code, 200)
        stored = ChatMessage.objects.get(id=message['id'])
        self.assertEqual(stored.author_id, self.author.id)
        self.assertEqual(stored.created_at, original_created_at)


class ChatMessageDeleteApiTests(TestCase):
    """Authors can delete their own message; the thread keeps a tombstone."""

    def setUp(self):
        self.author = User.objects.create_user(username='delete-author@example.com', email='delete-author@example.com', password='secure-pass-123')
        self.other = User.objects.create_user(username='delete-other@example.com', email='delete-other@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Delete Workspace', slug='delete-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.author, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.other, role='member')
        self.conversation = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.author.id}:{self.other.id}')
        self.conversation.participants.add(self.author, self.other)
        self.client.force_login(self.author)

    def post_channel_message(self, text='Original channel text'):
        response = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'general', 'message': text}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        return response.json()['message']

    def post_direct_message(self, text='Original direct text'):
        response = self.client.post(
            reverse('direct-message-list', args=[self.conversation.id]),
            data=json.dumps({'message': text}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        return response.json()['message']

    def delete_channel(self, message_id):
        return self.client.delete(reverse('chat-message-detail', args=[message_id]))

    def delete_direct(self, message_id):
        return self.client.delete(reverse('direct-message-detail', args=[message_id]))

    def test_the_author_can_delete_a_channel_message_and_it_becomes_a_tombstone(self):
        message = self.post_channel_message()
        self.assertIsNone(message['deleted_at'])

        response = self.delete_channel(message['id'])
        self.assertEqual(response.status_code, 200)
        deleted = response.json()['message']
        self.assertIsNotNone(deleted['deleted_at'])
        self.assertEqual(deleted['message'], '')

        stored = ChatMessage.objects.get(id=message['id'])
        self.assertIsNotNone(stored.deleted_at)
        self.assertEqual(stored.message, '', 'the text is cleared, not just hidden')

    def test_the_author_can_delete_a_direct_message_and_it_becomes_a_tombstone(self):
        message = self.post_direct_message()

        response = self.delete_direct(message['id'])
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.json()['message']['deleted_at'])
        stored = DirectMessage.objects.get(id=message['id'])
        self.assertEqual(stored.message, '')
        self.assertIsNotNone(stored.deleted_at)

    def test_the_other_participant_sees_the_tombstone_and_never_the_text(self):
        message = self.post_direct_message()
        self.assertEqual(self.delete_direct(message['id']).status_code, 200)

        self.client.force_login(self.other)
        listed = self.client.get(reverse('direct-message-list', args=[self.conversation.id])).json()['messages']
        entry = next(item for item in listed if item['id'] == message['id'])
        self.assertEqual(entry['message'], '')
        self.assertIsNotNone(entry['deleted_at'])
        self.assertNotIn('Original direct text', json.dumps(listed), 'the body is gone from the payload')

    def test_a_member_cannot_delete_someone_elses_channel_message(self):
        message = self.post_channel_message()
        self.client.force_login(self.other)

        response = self.delete_channel(message['id'])
        self.assertEqual(response.status_code, 403)
        stored = ChatMessage.objects.get(id=message['id'])
        self.assertIsNone(stored.deleted_at)
        self.assertEqual(stored.message, 'Original channel text')

    def test_a_participant_cannot_delete_someone_elses_direct_message(self):
        message = self.post_direct_message()
        self.client.force_login(self.other)

        self.assertEqual(self.delete_direct(message['id']).status_code, 403)
        self.assertEqual(DirectMessage.objects.get(id=message['id']).message, 'Original direct text')

    def test_a_non_participant_cannot_reach_someone_elses_direct_message(self):
        message = self.post_direct_message()
        stranger = User.objects.create_user(username='delete-stranger@example.com', email='delete-stranger@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=stranger, role='member')
        self.client.force_login(stranger)

        self.assertEqual(self.delete_direct(message['id']).status_code, 404)
        self.assertIsNone(DirectMessage.objects.get(id=message['id']).deleted_at)

    def test_deleting_clears_the_attachments_as_well_as_the_text(self):
        message = self.post_channel_message()
        ChatMessage.objects.filter(id=message['id']).update(
            shared_files=[{'id': 1, 'original_name': 'brief.pdf', 'url': '/media/brief.pdf'}],
            shared_documents=[{'id': 2, 'title': 'Kickoff notes'}],
        )

        response = self.delete_channel(message['id'])
        self.assertEqual(response.status_code, 200)
        entry = response.json()['message']
        self.assertEqual(entry['shared_files'], [])
        self.assertEqual(entry['shared_documents'], [])
        stored = ChatMessage.objects.get(id=message['id'])
        self.assertEqual(stored.shared_files, [], 'an attachment left behind would survive the delete')
        self.assertEqual(stored.shared_documents, [])

    def test_deleting_clears_the_reactions_so_the_tombstone_holds_nothing(self):
        message = self.post_channel_message()
        ChatMessageReaction.objects.create(message_id=message['id'], user=self.author, emoji='\U0001F44D')
        ChatMessageReaction.objects.create(message_id=message['id'], user=self.other, emoji='\U0001F389')

        self.assertEqual(self.delete_channel(message['id']).status_code, 200)
        self.assertEqual(ChatMessageReaction.objects.filter(message_id=message['id']).count(), 0)

    def test_deleting_twice_is_not_an_error_and_the_first_tombstone_stands(self):
        message = self.post_channel_message()
        first = self.delete_channel(message['id']).json()['message']

        second = self.delete_channel(message['id'])
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()['message']['deleted_at'], first['deleted_at'])

    def test_a_deleted_message_can_no_longer_be_edited(self):
        message = self.post_channel_message()
        self.assertEqual(self.delete_channel(message['id']).status_code, 200)

        response = self.client.patch(
            reverse('chat-message-detail', args=[message['id']]),
            data=json.dumps({'message': 'Restored by an edit'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 409)
        stored = ChatMessage.objects.get(id=message['id'])
        self.assertEqual(stored.message, '', 'an edit must not refill a tombstone')
        self.assertIsNotNone(stored.deleted_at)

    def test_a_reply_keeps_its_parent_and_the_thread_keeps_its_shape(self):
        parent = self.post_channel_message('The original question')
        reply = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'general', 'message': 'Answering that', 'parent_id': parent['id']}),
            content_type='application/json',
        ).json()['message']

        self.assertEqual(self.delete_channel(parent['id']).status_code, 200)
        listed = self.client.get(reverse('chat-message-list', args=[self.workspace.id])).json()['messages']
        entry = next(item for item in listed if item['id'] == reply['id'])
        self.assertEqual(entry['parent_id'], parent['id'], 'the reply is not orphaned by the delete')
        self.assertEqual(entry['message'], 'Answering that', 'the reply itself is untouched')

    def test_a_tombstone_carries_no_receipt_tick(self):
        message = self.post_channel_message()
        # A read mark on the other member is what puts the tick on the message;
        # it survives the delete, so a false receipt afterwards can only be the
        # tombstone guard and not a missing reader.
        ChannelReadState.objects.create(workspace=self.workspace, user=self.other, channel_name='general', last_read_at=timezone.now())
        self.client.force_login(self.author)
        before = self.client.get(reverse('chat-message-list', args=[self.workspace.id])).json()['messages']
        self.assertTrue(next(item for item in before if item['id'] == message['id'])['read'])

        self.assertEqual(self.delete_channel(message['id']).status_code, 200)
        after = self.client.get(reverse('chat-message-list', args=[self.workspace.id])).json()['messages']
        entry = next(item for item in after if item['id'] == message['id'])
        self.assertFalse(entry['delivered'], 'there is no body left for a reader to reach')
        self.assertFalse(entry['read'])

    def test_the_conversation_list_flags_a_deleted_last_message(self):
        message = self.post_direct_message('The last thing said')
        self.client.force_login(self.other)
        listed = self.client.get(reverse('direct-conversation-list', args=[self.workspace.id])).json()['conversations']
        entry = next(item for item in listed if item['id'] == self.conversation.id)
        self.assertEqual(entry['last_message'], 'The last thing said')
        self.assertFalse(entry['last_message_deleted'])

        self.client.force_login(self.author)
        self.assertEqual(self.delete_direct(message['id']).status_code, 200)
        self.client.force_login(self.other)
        listed = self.client.get(reverse('direct-conversation-list', args=[self.workspace.id])).json()['conversations']
        entry = next(item for item in listed if item['id'] == self.conversation.id)
        self.assertEqual(entry['last_message'], '')
        self.assertTrue(entry['last_message_deleted'], 'the preview must say deleted, not read as an empty chat')


class ChatReceiptApiTests(TestCase):
    """One tick while the other side is around, two once they have read.

    "Around" is the middleware's last_seen_at inside the same ten minute window
    the frontend uses, so a member who is away shows no tick at all.
    """

    def setUp(self):
        cache.clear()
        self.author = User.objects.create_user(username='receipt-author@example.com', email='receipt-author@example.com', password='secure-pass-123')
        self.reader = User.objects.create_user(username='receipt-reader@example.com', email='receipt-reader@example.com', password='secure-pass-123')
        self.third = User.objects.create_user(username='receipt-third@example.com', email='receipt-third@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Receipt Workspace', slug='receipt-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.author, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.reader, role='member')
        Membership.objects.create(workspace=self.workspace, user=self.third, role='member')
        self.conversation = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.author.id}:{self.reader.id}')
        self.conversation.participants.add(self.author, self.reader)
        self.group = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.author.id}:{self.reader.id}:{self.third.id}')
        self.group.participants.add(self.author, self.reader, self.third)
        self.client.force_login(self.author)

    def set_last_seen(self, user, minutes_ago):
        UserProfile.objects.update_or_create(user=user, defaults={'last_seen_at': timezone.now() - timedelta(minutes=minutes_ago)})

    def post_direct(self, conversation, text='Receipt text'):
        response = self.client.post(
            reverse('direct-message-list', args=[conversation.id]),
            data=json.dumps({'message': text}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        return response.json()['message']['id']

    def post_channel(self, text='Receipt text'):
        response = self.client.post(
            reverse('chat-message-list', args=[self.workspace.id]),
            data=json.dumps({'channel': 'general', 'message': text}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        return response.json()['message']['id']

    def direct_entry(self, conversation, message_id):
        self.client.force_login(self.author)
        listed = self.client.get(reverse('direct-message-list', args=[conversation.id])).json()['messages']
        return next(item for item in listed if item['id'] == message_id)

    def channel_entry(self, message_id):
        self.client.force_login(self.author)
        listed = self.client.get(reverse('chat-message-list', args=[self.workspace.id])).json()['messages']
        return next(item for item in listed if item['id'] == message_id)

    def read_target(self, user, target_type, target_id):
        self.client.force_login(user)
        response = self.client.patch(
            reverse('notification-list', args=[self.workspace.id]),
            data=json.dumps({'target_type': target_type, 'target_id': str(target_id)}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)

    def test_an_away_reader_leaves_a_direct_message_unticked(self):
        message_id = self.post_direct(self.conversation)
        self.set_last_seen(self.reader, 30)

        entry = self.direct_entry(self.conversation, message_id)
        self.assertFalse(entry['delivered'])
        self.assertFalse(entry['read'])

    def test_one_tick_once_the_reader_is_around(self):
        message_id = self.post_direct(self.conversation)
        self.set_last_seen(self.reader, 0)

        entry = self.direct_entry(self.conversation, message_id)
        self.assertTrue(entry['delivered'])
        self.assertFalse(entry['read'])

    def test_a_channel_with_nobody_else_in_it_never_reaches_the_read_tick(self):
        """A workspace you are alone in has nobody who could have read the message."""
        solo = Workspace.objects.create(name='Solo Receipt Workspace', slug='solo-receipt-workspace')
        Membership.objects.create(workspace=solo, user=self.author, role='owner')
        self.client.force_login(self.author)
        response = self.client.post(
            reverse('chat-message-list', args=[solo.id]),
            data=json.dumps({'channel': 'general', 'message': 'Alone in here'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        message_id = response.json()['message']['id']

        self.client.force_login(self.author)
        listed = self.client.get(reverse('chat-message-list', args=[solo.id])).json()['messages']
        entry = next(item for item in listed if item['id'] == message_id)
        self.assertFalse(entry['delivered'], 'nobody else is around to receive it')
        self.assertFalse(entry['read'], 'nobody else could have read it')

    def test_two_ticks_once_the_reader_has_opened_the_thread(self):
        message_id = self.post_direct(self.conversation)
        self.set_last_seen(self.reader, 0)
        self.read_target(self.reader, 'direct_conversation', self.conversation.id)

        entry = self.direct_entry(self.conversation, message_id)
        self.assertTrue(entry['delivered'])
        self.assertTrue(entry['read'])

    def test_only_messages_at_or_before_the_mark_are_read(self):
        first_id = self.post_direct(self.conversation, 'Before the reader read the thread')
        self.set_last_seen(self.reader, 0)
        self.read_target(self.reader, 'direct_conversation', self.conversation.id)
        self.client.force_login(self.author)
        second_id = self.post_direct(self.conversation, 'Posted after the reader read the thread')

        self.assertTrue(self.direct_entry(self.conversation, first_id)['read'])
        self.assertFalse(self.direct_entry(self.conversation, second_id)['read'])

    def test_a_group_thread_needs_every_participant_before_the_second_tick(self):
        message_id = self.post_direct(self.group)
        self.set_last_seen(self.reader, 0)
        self.set_last_seen(self.third, 0)
        self.read_target(self.reader, 'direct_conversation', self.group.id)

        entry = self.direct_entry(self.group, message_id)
        self.assertTrue(entry['delivered'])
        self.assertFalse(entry['read'])

        self.read_target(self.third, 'direct_conversation', self.group.id)
        self.assertTrue(self.direct_entry(self.group, message_id)['read'])

    def test_reading_the_conversation_list_directly_also_advances_the_mark(self):
        message_id = self.post_direct(self.conversation)
        self.set_last_seen(self.reader, 0)

        self.client.force_login(self.reader)
        self.client.get(reverse('direct-message-list', args=[self.conversation.id]))

        self.assertTrue(self.direct_entry(self.conversation, message_id)['read'])

    def test_another_participants_message_reports_no_receipt(self):
        self.set_last_seen(self.author, 0)
        self.client.force_login(self.reader)
        message_id = self.post_direct(self.conversation, 'Sent by the reader')

        entry = self.direct_entry(self.conversation, message_id)
        self.assertFalse(entry['delivered'])
        self.assertFalse(entry['read'])

    def test_a_channel_message_needs_every_member_before_the_second_tick(self):
        message_id = self.post_channel()
        self.set_last_seen(self.reader, 0)
        self.set_last_seen(self.third, 0)

        entry = self.channel_entry(message_id)
        self.assertTrue(entry['delivered'])
        self.assertFalse(entry['read'])

        self.read_target(self.reader, 'chat_channel', 'general')
        self.assertFalse(self.channel_entry(message_id)['read'])

        self.read_target(self.third, 'chat_channel', 'general')
        self.assertTrue(self.channel_entry(message_id)['read'])

    def test_a_channel_message_is_unticked_while_every_reader_is_away(self):
        message_id = self.post_channel()
        self.set_last_seen(self.reader, 30)
        self.set_last_seen(self.third, 30)

        entry = self.channel_entry(message_id)
        self.assertFalse(entry['delivered'])
        self.assertFalse(entry['read'])

    def test_a_read_ahead_of_the_message_only_ticks_that_message(self):
        """A mark left before the post does not read the post."""
        self.set_last_seen(self.reader, 0)
        self.read_target(self.reader, 'direct_conversation', self.conversation.id)
        self.client.force_login(self.author)
        message_id = self.post_direct(self.conversation, 'Posted after the reader last opened the thread')

        entry = self.direct_entry(self.conversation, message_id)
        self.assertTrue(entry['delivered'])
        self.assertFalse(entry['read'])

    def test_a_crafted_conversation_target_writes_no_read_state(self):
        stranger = DirectConversation.objects.create(workspace=self.workspace, conversation_key=f'{self.reader.id}:{self.third.id}')
        stranger.participants.add(self.reader, self.third)

        self.read_target(self.author, 'direct_conversation', stranger.id)

        self.assertFalse(DirectConversationRead.objects.filter(conversation=stranger).exists())
        self.assertFalse(DirectConversationRead.objects.filter(conversation=self.conversation, user=self.author).exists())

    def test_a_non_chat_target_writes_no_read_state(self):
        self.read_target(self.author, 'task', 1)

        self.assertFalse(DirectConversationRead.objects.exists())
        self.assertFalse(ChannelReadState.objects.exists())


class PersonalPlannerApiTests(TestCase):
    """A member's own planner, and the fact that it belongs to nobody else.

    The isolation assertions here are the feature, not extra coverage. These rows
    live in the same database as team tasks, so what makes them private is that
    every read is scoped to the caller - if one of these fails, the planner is not
    private, whatever the UI shows.
    """

    def setUp(self):
        self.owner = User.objects.create_user(username='planner-owner@example.com', email='planner-owner@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='planner-member@example.com', email='planner-member@example.com', password='secure-pass-123')
        self.other_member = User.objects.create_user(username='planner-other@example.com', email='planner-other@example.com', password='secure-pass-123')
        self.outsider = User.objects.create_user(username='planner-outsider@example.com', email='planner-outsider@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Planner Workspace', slug='planner-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        # A manager stripped of every capability. Planning a day is not team work,
        # so an empty permission set must not cost them this.
        Membership.objects.create(workspace=self.workspace, user=self.member, role='manager', permissions=[])
        Membership.objects.create(workspace=self.workspace, user=self.other_member, role='member')
        self.elsewhere = Workspace.objects.create(name='Planner Elsewhere', slug='planner-elsewhere')
        Membership.objects.create(workspace=self.elsewhere, user=self.owner, role='owner')

    def _as(self, user):
        self.client.force_login(user)

    def _planners_url(self, workspace=None):
        return reverse('personal-planner-list', args=[(workspace or self.workspace).id])

    def _planner_detail_url(self, planner_id, workspace=None):
        return reverse('personal-planner-detail', args=[(workspace or self.workspace).id, planner_id])

    def _task_detail_url(self, task_id, workspace=None):
        return reverse('personal-task-detail', args=[(workspace or self.workspace).id, task_id])

    def _add_task(self, title, workspace=None, **extra):
        return self.client.post(
            reverse('personal-task-list', args=[(workspace or self.workspace).id]),
            data=json.dumps({'title': title, **extra}),
            content_type='application/json',
        )

    def test_a_member_with_no_team_capabilities_can_still_plan_their_day(self):
        self._as(self.member)
        response = self._add_task('Draft the handover notes')
        self.assertEqual(response.status_code, 201)

        listed = self.client.get(self._planners_url()).json()
        # A default planner appears on first use, so the page needs no setup step.
        self.assertEqual([planner['name'] for planner in listed['planners']], ['My day'])
        self.assertEqual([task['title'] for task in listed['tasks']], ['Draft the handover notes'])
        self.assertEqual(response.json()['task']['planner_id'], listed['planners'][0]['id'])
        self.assertEqual(listed['planners'][0]['task_count'], 1)

    def test_a_personal_task_never_reaches_the_team_task_reads(self):
        self._as(self.member)
        self._add_task('Private errand')

        team = self.client.get(reverse('task-list'), HTTP_X_WORKSPACE_ID=str(self.workspace.id))
        self.assertEqual(team.status_code, 200)
        self.assertEqual(team.json()['tasks'], [])
        self.assertEqual(Task.objects.count(), 0)

    def test_another_member_cannot_see_or_change_what_is_not_theirs(self):
        self._as(self.member)
        self._add_task('Private errand')
        mine = self.client.get(self._planners_url()).json()
        planner_id, task_id = mine['planners'][0]['id'], mine['tasks'][0]['id']

        self._as(self.other_member)
        theirs = self.client.get(self._planners_url()).json()
        self.assertEqual(theirs['planners'], [])
        self.assertEqual(theirs['tasks'], [])

        # Reported as missing rather than forbidden, so the response does not even
        # confirm that another member's planner exists.
        self.assertEqual(self.client.patch(self._planner_detail_url(planner_id), data=json.dumps({'name': 'Renamed'}), content_type='application/json').status_code, 404)
        self.assertEqual(self.client.delete(self._planner_detail_url(planner_id)).status_code, 404)
        self.assertEqual(self.client.patch(self._task_detail_url(task_id), data=json.dumps({'title': 'Renamed'}), content_type='application/json').status_code, 404)
        self.assertEqual(self.client.delete(self._task_detail_url(task_id)).status_code, 404)

        self.assertEqual(PersonalTask.objects.get(id=task_id).title, 'Private errand')

    def test_a_task_cannot_be_filed_into_somebody_elses_planner(self):
        self._as(self.member)
        self._add_task('Private errand')
        planner_id = self.client.get(self._planners_url()).json()['planners'][0]['id']

        self._as(self.other_member)
        self.assertEqual(self._add_task('Snuck in', planner_id=planner_id).status_code, 404)
        self.assertEqual(PersonalTask.objects.count(), 1)

    def test_the_owner_comes_from_the_session_not_the_request_body(self):
        self._as(self.member)
        response = self.client.post(
            reverse('personal-task-list', args=[self.workspace.id]),
            data=json.dumps({'title': 'Mine', 'owner': self.other_member.id, 'owner_id': self.other_member.id}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(PersonalTask.objects.get(id=response.json()['task']['id']).owner, self.member)

    def test_completion_is_stamped_from_the_server_clock(self):
        self._as(self.member)
        task_id = self._add_task('Book the room').json()['task']['id']
        url = self._task_detail_url(task_id)

        done = self.client.patch(url, data=json.dumps({'is_done': True, 'completed_at': '1999-01-01T00:00:00Z'}), content_type='application/json').json()['task']
        self.assertTrue(done['is_done'])
        self.assertNotEqual(done['completed_at'], '')
        self.assertFalse(done['completed_at'].startswith('1999'))

        reopened = self.client.patch(url, data=json.dumps({'is_done': False}), content_type='application/json').json()['task']
        self.assertEqual(reopened['completed_at'], '')

    def test_a_planner_is_scoped_to_the_workspace_it_was_made_in(self):
        # The same person can belong to several workspaces; a planner made in one
        # must not be reachable through another, or the URL becomes a way round the
        # membership check.
        self._as(self.owner)
        self._add_task('Private errand')
        planner_id = self.client.get(self._planners_url()).json()['planners'][0]['id']

        self.assertEqual(self.client.get(self._planners_url(self.elsewhere)).json()['planners'], [])
        self.assertEqual(self.client.delete(self._planner_detail_url(planner_id, self.elsewhere)).status_code, 404)
        self.assertEqual(PersonalPlanner.objects.count(), 1)

    def test_a_task_is_scoped_to_the_workspace_it_was_made_in(self):
        # Same reason as the planner above, and the same way round the membership
        # check: reaching the row by id through a workspace it is not in.
        self._as(self.owner)
        task_id = self._add_task('Private errand').json()['task']['id']

        self.assertEqual(self.client.get(self._planners_url(self.elsewhere)).json()['tasks'], [])
        self.assertEqual(self.client.patch(self._task_detail_url(task_id, self.elsewhere), data=json.dumps({'title': 'Taken'}), content_type='application/json').status_code, 404)
        self.assertEqual(self.client.delete(self._task_detail_url(task_id, self.elsewhere)).status_code, 404)
        self.assertEqual(PersonalTask.objects.get(id=task_id).title, 'Private errand')

    def test_tasks_can_be_moved_between_planners(self):
        self._as(self.member)
        task_id = self._add_task('Private errand').json()['task']['id']
        created = self.client.post(self._planners_url(), data=json.dumps({'name': 'Weekend'}), content_type='application/json')
        self.assertEqual(created.status_code, 201)

        moved = self.client.patch(self._task_detail_url(task_id), data=json.dumps({'planner_id': created.json()['planner']['id']}), content_type='application/json')
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()['task']['planner_id'], created.json()['planner']['id'])

    def test_deleting_a_planner_takes_its_tasks_with_it(self):
        self._as(self.member)
        self._add_task('Private errand')
        planner_id = self.client.get(self._planners_url()).json()['planners'][0]['id']

        self.assertEqual(self.client.delete(self._planner_detail_url(planner_id)).status_code, 200)
        self.assertEqual(PersonalTask.objects.count(), 0)

    def test_duplicate_planner_names_are_rejected(self):
        self._as(self.member)
        body = json.dumps({'name': 'Weekend'})
        self.assertEqual(self.client.post(self._planners_url(), data=body, content_type='application/json').status_code, 201)
        self.assertEqual(self.client.post(self._planners_url(), data=body, content_type='application/json').status_code, 400)

    def test_a_non_member_cannot_reach_the_planner(self):
        self._as(self.outsider)
        self.assertEqual(self.client.get(self._planners_url()).status_code, 403)
        self.assertEqual(self._add_task('Not mine').status_code, 403)

    def test_a_task_needs_a_title(self):
        self._as(self.member)
        self.assertEqual(self._add_task('   ').status_code, 400)

    def test_a_due_date_must_be_a_day_rather_than_a_timestamp(self):
        self._as(self.member)
        self.assertEqual(self._add_task('Errand', due_date='2026-09-05T10:00:00Z').status_code, 400)

        accepted = self._add_task('Errand', due_date='2026-09-05')
        self.assertEqual(accepted.status_code, 201)
        self.assertEqual(accepted.json()['task']['due_date'], '2026-09-05')

    def _patch_task(self, task_id, body):
        return self.client.patch(self._task_detail_url(task_id), data=json.dumps(body), content_type='application/json')

    def test_progress_starts_at_zero_and_is_saved_as_entered(self):
        self._as(self.member)
        created = self._add_task('Write report')
        self.assertEqual(created.json()['task']['progress_percent'], 0)
        task_id = created.json()['task']['id']

        updated = self._patch_task(task_id, {'progress_percent': 40})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()['task']['progress_percent'], 40)
        self.assertEqual(PersonalTask.objects.get(id=task_id).progress_percent, 40)

    def test_progress_must_be_a_whole_number_from_0_to_100(self):
        self._as(self.member)
        task_id = self._add_task('Write report').json()['task']['id']
        for bad in (-10, 110, 'half', None, True, 12.5):
            with self.subTest(value=bad):
                self.assertEqual(self._patch_task(task_id, {'progress_percent': bad}).status_code, 400)
        self.assertEqual(PersonalTask.objects.get(id=task_id).progress_percent, 0)
        self.assertEqual(self._add_task('Too far', progress_percent=101).status_code, 400)

    def test_finishing_a_task_reads_100_and_reopening_starts_it_over(self):
        self._as(self.member)
        task_id = self._add_task('Write report').json()['task']['id']
        self._patch_task(task_id, {'progress_percent': 30})

        done = self._patch_task(task_id, {'is_done': True})
        self.assertEqual(done.json()['task']['progress_percent'], 100)

        reopened = self._patch_task(task_id, {'is_done': False})
        self.assertEqual(reopened.json()['task']['progress_percent'], 0)

        self._patch_task(task_id, {'is_done': True})
        kept = self._patch_task(task_id, {'is_done': False, 'progress_percent': 70})
        self.assertEqual(kept.json()['task']['progress_percent'], 70)

    def test_a_due_time_is_kept_beside_its_date(self):
        self._as(self.member)
        created = self._add_task('Stand-up', due_date='2026-09-05', due_time='09:30')
        self.assertEqual(created.status_code, 201)
        # HH:MM, the shape an <input type="time"> reads and writes.
        self.assertEqual(created.json()['task']['due_time'], '09:30')

        task_id = created.json()['task']['id']
        self.assertEqual(PersonalTask.objects.get(id=task_id).due_time, time(9, 30))

        # A task with no time keeps an empty string rather than null, so the field
        # on the client is never nullish.
        bare = self._add_task('Errand', due_date='2026-09-05')
        self.assertEqual(bare.json()['task']['due_time'], '')

    def test_a_due_time_must_be_a_clock_reading(self):
        self._as(self.member)
        self.assertEqual(self._add_task('Errand', due_date='2026-09-05', due_time='25:00').status_code, 400)
        self.assertEqual(self._add_task('Errand', due_date='2026-09-05', due_time='2026-09-05').status_code, 400)

    def test_a_due_time_without_a_date_is_refused(self):
        # A clock reading belongs to a day, so half a moment is a client bug worth
        # reporting rather than a row that cannot be rendered or compared.
        self._as(self.member)
        self.assertEqual(self._add_task('Errand', due_time='09:30').status_code, 400)
        self.assertEqual(PersonalTask.objects.count(), 0)

    def test_clearing_the_date_takes_the_time_with_it(self):
        # The client clears the day first and the moment goes with it, so an undated
        # task can never be left holding a time.
        self._as(self.member)
        task_id = self._add_task('Stand-up', due_date='2026-09-05', due_time='09:30').json()['task']['id']

        cleared = self.client.patch(
            self._task_detail_url(task_id),
            data=json.dumps({'due_date': ''}),
            content_type='application/json',
        )
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()['task']['due_date'], '')
        self.assertEqual(cleared.json()['task']['due_time'], '')
        self.assertIsNone(PersonalTask.objects.get(id=task_id).due_time)

    def test_a_time_cannot_be_added_to_an_undated_task(self):
        self._as(self.member)
        task_id = self._add_task('Errand').json()['task']['id']

        response = self.client.patch(
            self._task_detail_url(task_id),
            data=json.dumps({'due_time': '09:30'}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(PersonalTask.objects.get(id=task_id).due_time)


class DisplayDateTests(TestCase):
    """The server writes dates for people the same way the UI does: DD-MM-YY.

    Wording that reaches a person - an activity line, a notification body, a
    search result title - is formatted here, while anything a client reads back
    or compares stays ISO. These tests pin the human half of that split.
    """

    def test_a_date_only_value_reads_as_day_month_year(self):
        self.assertEqual(display_date(date(2026, 9, 5)), '05-09-26')

    def test_a_moment_in_time_keeps_the_clock_beside_it_when_asked(self):
        moment = timezone.make_aware(datetime(2026, 9, 5, 14, 5))
        self.assertEqual(display_date(moment), '05-09-26')
        self.assertEqual(display_date(moment, with_time=True), '05-09-26 14:05')

    def test_nothing_rather_than_a_broken_date(self):
        self.assertEqual(display_date(None), '')
        self.assertEqual(display_date(''), '')


FAKE_ASSET = {
    'public_id': 'workspace/1/notes',
    'resource_type': 'raw',
    'type': 'private',
    'version': '1730000000',
    'format': 'txt',
}


@override_settings(WORKSPACE_CLOUD_STORAGE_ENABLED=True)
class CloudStorageHelperTests(TestCase):
    """The service module itself, with no real Cloudinary account in reach."""

    def test_the_env_example_placeholder_does_not_count_as_configured(self):
        # A deployment that copied .env.example without filling it in would
        # otherwise attempt (and log) a failing upload for every file.
        with mock.patch.dict('os.environ', {'CLOUDINARY_URL': cloud_storage.PLACEHOLDER_URL}):
            self.assertFalse(cloud_storage.is_configured())

    def test_the_suite_never_reaches_cloudinary(self):
        with mock.patch.dict('os.environ', {'CLOUDINARY_URL': 'cloudinary://k:s@demo'}):
            with override_settings(WORKSPACE_CLOUD_STORAGE_ENABLED=False):
                self.assertFalse(cloud_storage.is_configured())

    def test_unconfigured_environment_stores_nothing(self):
        with mock.patch.dict('os.environ', {'CLOUDINARY_URL': ''}):
            self.assertFalse(cloud_storage.is_configured())
            self.assertEqual(cloud_storage.upload(io.BytesIO(b'x'), 'folder'), {})
            self.assertEqual(cloud_storage.download_url(FAKE_ASSET), '')
            self.assertEqual(cloud_storage.delivery_url(FAKE_ASSET), '')
            self.assertFalse(cloud_storage.destroy(FAKE_ASSET))

    def test_upload_failure_is_swallowed_so_the_local_copy_still_serves(self):
        with mock.patch.dict('os.environ', {'CLOUDINARY_URL': 'cloudinary://k:s@demo'}):
            with mock.patch('cloudinary.uploader.upload', side_effect=RuntimeError('network down')):
                with self.assertLogs('tasks.cloud_storage', level='ERROR'):
                    self.assertEqual(cloud_storage.upload(io.BytesIO(b'x'), 'folder'), {})

    def test_upload_records_what_is_needed_to_find_the_asset_again(self):
        api_result = {'public_id': 'workspace/3/notes', 'resource_type': 'raw', 'type': 'private', 'version': 1730000001, 'format': ''}
        with mock.patch.dict('os.environ', {'CLOUDINARY_URL': 'cloudinary://k:s@demo'}):
            with mock.patch('cloudinary.uploader.upload', return_value=api_result) as uploader:
                asset = cloud_storage.upload(io.BytesIO(b'x'), 'workspace/3')
        self.assertEqual(uploader.call_args.kwargs['folder'], 'workspace/3')
        # Documents must not be publicly deliverable.
        self.assertEqual(uploader.call_args.kwargs['type'], 'private')
        self.assertEqual(asset['public_id'], 'workspace/3/notes')
        self.assertEqual(asset['version'], '1730000001')

    def test_a_large_upload_is_read_back_from_disk_not_from_the_request(self):
        # Saving the FileField can move a temporary upload rather than copy it,
        # so the request object is not a reliable second source of the bytes.
        stored = SimpleUploadedFile('notes.txt', b'hello', content_type='text/plain')
        with mock.patch.dict('os.environ', {'CLOUDINARY_URL': 'cloudinary://k:s@demo'}):
            with mock.patch('cloudinary.uploader.upload', return_value={'public_id': 'p'}) as uploader:
                cloud_storage.upload_stored_file(stored, 'workspace/9')
        self.assertEqual(uploader.call_count, 1)

    def test_an_unreadable_stored_file_does_not_break_the_upload_response(self):
        unreadable = mock.Mock(open=mock.Mock(side_effect=OSError('gone')))
        with mock.patch.dict('os.environ', {'CLOUDINARY_URL': 'cloudinary://k:s@demo'}):
            with self.assertLogs('tasks.cloud_storage', level='ERROR'):
                self.assertEqual(cloud_storage.upload_stored_file(unreadable, 'workspace/9'), {})

    def test_download_url_expires_and_delivery_url_carries_the_version(self):
        with mock.patch.dict('os.environ', {'CLOUDINARY_URL': 'cloudinary://key:secret@demo'}):
            download = cloud_storage.download_url(FAKE_ASSET, attachment_name='notes.txt')
            image = dict(FAKE_ASSET, resource_type='image', type='authenticated', format='webp')
            delivery = cloud_storage.delivery_url(image, transformation={'width': 64, 'crop': 'fill'})
        self.assertIn('expires_at=', download)
        self.assertIn('signature=', download)
        # A version-less delivery URL keeps serving pre-replacement bytes.
        self.assertIn('/v1730000000/', delivery)
        self.assertTrue(delivery.startswith('https://'))
        self.assertIn('/authenticated/s--', delivery)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class CloudBackedDownloadTests(TestCase):
    """Uploads survive the container disk being wiped, and stay membership-gated."""

    def setUp(self):
        self.owner = User.objects.create_user(username='cloud-owner@example.com', email='cloud-owner@example.com', password='secure-pass-123')
        self.outsider = User.objects.create_user(username='cloud-outsider@example.com', email='cloud-outsider@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Cloud Co', slug='cloud-co')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        self.signed = 'https://api.cloudinary.com/v1_1/demo/raw/download?signature=abc&expires_at=1'

    def test_workspace_upload_records_the_asset_and_never_returns_its_link(self):
        self.client.force_login(self.owner)
        with mock.patch('tasks.workspace_tools.cloud_storage.upload_stored_file', return_value=FAKE_ASSET):
            response = self.client.post(
                reverse('workspace-file-list', args=[self.workspace.id]),
                {'file': SimpleUploadedFile('notes.txt', b'hello', content_type='text/plain')},
            )
        self.assertEqual(response.status_code, 201)
        item = WorkspaceFile.objects.get()
        self.assertEqual(item.cloudinary_asset, FAKE_ASSET)
        self.assertEqual(item.cloudinary_public_id, FAKE_ASSET['public_id'])
        self.assertNotIn('cloudinary', response.json()['file']['url'])

    def test_workspace_download_falls_back_to_cloudinary_after_a_redeploy(self):
        item = WorkspaceFile.objects.create(
            workspace=self.workspace, file='workspace-files/wiped.txt', original_name='wiped.txt',
            size=5, uploaded_by=self.owner, cloudinary_asset=FAKE_ASSET,
        )
        self.client.force_login(self.owner)
        with mock.patch('tasks.cloud_downloads.cloud_storage.download_url', return_value=self.signed) as signer:
            response = self.client.get(reverse('workspace-file-download', args=[item.id]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], self.signed)
        # A text file is not previewable, so it is delivered as a named download.
        self.assertEqual(signer.call_args.kwargs['attachment_name'], 'wiped.txt')

    def test_previewable_types_are_still_served_inline_from_cloudinary(self):
        item = WorkspaceFile.objects.create(
            workspace=self.workspace, file='', original_name='diagram.png',
            size=5, uploaded_by=self.owner, cloudinary_asset=dict(FAKE_ASSET, resource_type='image', format='png'),
        )
        self.client.force_login(self.owner)
        with mock.patch('tasks.cloud_downloads.cloud_storage.download_url', return_value=self.signed) as signer:
            self.client.get(reverse('workspace-file-download', args=[item.id]))
            self.assertIsNone(signer.call_args.kwargs['attachment_name'])
            self.client.get(reverse('workspace-file-download', args=[item.id]) + '?download=1')
            self.assertEqual(signer.call_args.kwargs['attachment_name'], 'diagram.png')

    def test_a_non_member_is_refused_before_any_link_is_minted(self):
        item = WorkspaceFile.objects.create(
            workspace=self.workspace, file='', original_name='secret.txt',
            size=5, uploaded_by=self.owner, cloudinary_asset=FAKE_ASSET,
        )
        self.client.force_login(self.outsider)
        with mock.patch('tasks.cloud_downloads.cloud_storage.download_url', return_value=self.signed) as signer:
            response = self.client.get(reverse('workspace-file-download', args=[item.id]))
        self.assertEqual(response.status_code, 404)
        signer.assert_not_called()

    def test_deleting_a_workspace_file_removes_the_stored_asset(self):
        item = WorkspaceFile.objects.create(
            workspace=self.workspace, file='', original_name='notes.txt',
            size=5, uploaded_by=self.owner, cloudinary_asset=FAKE_ASSET,
        )
        self.client.force_login(self.owner)
        with mock.patch('tasks.workspace_tools.cloud_storage.destroy') as destroyer:
            self.client.delete(reverse('workspace-file-detail', args=[self.workspace.id, item.id]))
        destroyer.assert_called_once_with(FAKE_ASSET)

    def test_task_attachment_download_falls_back_to_cloudinary(self):
        task = Task.objects.create(workspace=self.workspace, title='Cloud task')
        attachment = TaskAttachment.objects.create(
            task=task, uploaded_by=self.owner, file='task-attachments/wiped.pdf',
            original_name='wiped.pdf', cloudinary_asset=FAKE_ASSET,
        )
        self.client.force_login(self.owner)
        with mock.patch('tasks.cloud_downloads.cloud_storage.download_url', return_value=self.signed):
            response = self.client.get(reverse('task-attachment-download', args=[attachment.id]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], self.signed)

    def test_task_attachment_without_any_copy_still_reports_unavailable(self):
        task = Task.objects.create(workspace=self.workspace, title='Cloud task')
        attachment = TaskAttachment.objects.create(
            task=task, uploaded_by=self.owner, file='task-attachments/wiped.pdf', original_name='wiped.pdf',
        )
        self.client.force_login(self.owner)
        response = self.client.get(reverse('task-attachment-download', args=[attachment.id]))
        self.assertEqual(response.status_code, 404)


class CloudBackedAvatarTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='avatar-owner@example.com', email='avatar-owner@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Avatar Co', slug='avatar-co')
        Membership.objects.create(workspace=self.workspace, user=self.user, role='owner')
        self.image_asset = {'public_id': 'avatars/1/face', 'resource_type': 'image', 'type': 'authenticated', 'version': '1730000000', 'format': 'webp'}
        self.signed = 'https://res.cloudinary.com/demo/image/authenticated/s--sig--/c_fill,w_128/v1730000000/avatars/1/face.webp'

    def test_avatar_url_is_offered_for_a_cloud_only_profile(self):
        profile = UserProfile.objects.create(user=self.user, cloudinary_asset=self.image_asset)
        self.assertEqual(profile.avatar_url, f'/api/users/{self.user.id}/avatar/')

    def test_download_redirects_to_a_resized_signed_image(self):
        UserProfile.objects.create(user=self.user, cloudinary_asset=self.image_asset)
        self.client.force_login(self.user)
        with mock.patch('tasks.auth_views.cloud_storage.delivery_url', return_value=self.signed) as signer:
            response = self.client.get(reverse('user-avatar-download', args=[self.user.id]) + '?size=128')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], self.signed)
        self.assertEqual(signer.call_args.kwargs['transformation']['width'], 128)

    def test_an_unlisted_size_falls_back_instead_of_minting_a_new_variant(self):
        UserProfile.objects.create(user=self.user, cloudinary_asset=self.image_asset)
        self.client.force_login(self.user)
        with mock.patch('tasks.auth_views.cloud_storage.delivery_url', return_value=self.signed) as signer:
            self.client.get(reverse('user-avatar-download', args=[self.user.id]) + '?size=999')
        self.assertEqual(signer.call_args.kwargs['transformation']['width'], AVATAR_DEFAULT_SIZE)


def _png_bytes(size=(40, 40)):
    from PIL import Image
    buffer = io.BytesIO()
    Image.new('RGB', size, (11, 11, 69)).save(buffer, format='PNG')
    return buffer.getvalue()


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class WorkspaceLogoTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='logo-owner@example.test', email='logo-owner@example.test', password='secure-pass-123')
        self.member = User.objects.create_user(username='logo-member@example.test', email='logo-member@example.test', password='secure-pass-123')
        self.outsider = User.objects.create_user(username='logo-outsider@example.test', email='logo-outsider@example.test', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Logo Co', slug='logo-co')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.url = reverse('workspace-logo', args=[self.workspace.id])

    def _upload(self, name='logo.png', content=None):
        return self.client.post(self.url, {'logo': SimpleUploadedFile(name, content if content is not None else _png_bytes(), content_type='image/png')})

    def test_an_owner_can_upload_a_logo_and_it_is_re_encoded_as_webp(self):
        self.client.force_login(self.owner)
        response = self._upload()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['logo_url'], f'/api/workspaces/{self.workspace.id}/logo/')
        self.workspace.refresh_from_db()
        # Re-encoding is what strips metadata, so the stored file must not be
        # whatever the browser sent.
        self.assertTrue(self.workspace.logo.name.endswith('.webp'))

    def test_a_member_can_see_the_logo_but_not_change_it(self):
        self.client.force_login(self.owner)
        self._upload()
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self._upload().status_code, 403)
        self.assertEqual(self.client.delete(self.url).status_code, 403)

    def test_someone_outside_the_workspace_sees_nothing(self):
        self.client.force_login(self.owner)
        self._upload()
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_a_file_that_is_not_the_image_it_claims_is_rejected(self):
        self.client.force_login(self.owner)
        response = self._upload(name='logo.png', content=b'MZ this is not a png')
        self.assertEqual(response.status_code, 400)
        self.workspace.refresh_from_db()
        self.assertFalse(self.workspace.logo)

    def test_an_unsupported_extension_is_rejected(self):
        self.client.force_login(self.owner)
        response = self.client.post(self.url, {'logo': SimpleUploadedFile('logo.svg', b'<svg/>', content_type='image/svg+xml')})
        self.assertEqual(response.status_code, 400)

    def test_removing_the_logo_clears_the_url(self):
        self.client.force_login(self.owner)
        self._upload()
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['logo_url'], '')
        self.workspace.refresh_from_db()
        self.assertFalse(self.workspace.logo)
        self.assertEqual(self.workspace.logo_url, '')

    def test_a_workspace_with_no_logo_reports_no_url(self):
        self.assertEqual(self.workspace.logo_url, '')
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_the_logo_url_reaches_the_client_through_the_workspace_list(self):
        self.client.force_login(self.owner)
        self._upload()
        payload = self.client.get(reverse('auth-me')).json()
        entry = next(item for item in payload['user']['workspaces'] if item['id'] == self.workspace.id)
        self.assertEqual(entry['logo_url'], f'/api/workspaces/{self.workspace.id}/logo/')

    def test_a_cloudinary_backed_logo_is_delivered_by_signed_url(self):
        self.workspace.cloudinary_asset = {'public_id': 'workspace-logos/1/mark', 'resource_type': 'image', 'type': 'authenticated', 'version': '1730000000', 'format': 'webp'}
        self.workspace.save(update_fields=['cloudinary_asset'])
        self.client.force_login(self.member)
        signed = 'https://res.cloudinary.com/demo/image/authenticated/s--sig--/c_fit,w_64/v1730000000/workspace-logos/1/mark.webp'
        with mock.patch('tasks.workspace_logo.cloud_storage.delivery_url', return_value=signed) as signer:
            response = self.client.get(self.url + '?size=64')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], signed)
        self.assertEqual(signer.call_args.kwargs['transformation']['width'], 64)

    def test_an_unlisted_delivery_size_falls_back(self):
        self.workspace.cloudinary_asset = {'public_id': 'workspace-logos/1/mark', 'resource_type': 'image', 'type': 'authenticated', 'version': '1730000000', 'format': 'webp'}
        self.workspace.save(update_fields=['cloudinary_asset'])
        self.client.force_login(self.member)
        with mock.patch('tasks.workspace_logo.cloud_storage.delivery_url', return_value='https://example.test/x') as signer:
            self.client.get(self.url + '?size=4096')
        self.assertEqual(signer.call_args.kwargs['transformation']['width'], 128)

    def test_replacing_a_logo_removes_the_old_cloudinary_asset(self):
        old = {'public_id': 'workspace-logos/1/old', 'resource_type': 'image', 'type': 'authenticated', 'version': '1', 'format': 'webp'}
        self.workspace.cloudinary_asset = old
        self.workspace.save(update_fields=['cloudinary_asset'])
        self.client.force_login(self.owner)
        with mock.patch('tasks.workspace_logo.cloud_storage.destroy') as destroyer:
            with mock.patch('tasks.workspace_logo.cloud_storage.upload', return_value={}):
                self._upload()
        destroyer.assert_called_once_with(old)
