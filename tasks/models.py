from django.db import models
import logging
import secrets
import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


def generate_invitation_token():
    # url-safe, unguessable secret used for the unauthenticated public preview
    # link mailed to the recipient - never derived from or exposing the row id.
    return secrets.token_urlsafe(32)


def private_screen_capture_storage():
    """Storage with no public base URL; captures are streamed by an audited API."""
    return FileSystemStorage(location=settings.PRIVATE_MEDIA_ROOT, base_url=None)


class Workspace(models.Model):
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('archived', 'Archived'),
    ]

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    members = models.ManyToManyField(User, through='Membership', related_name='workspaces')
    next_task_number = models.PositiveBigIntegerField(default=1)
    calendar_feed_token = models.CharField(max_length=64, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    logo = models.ImageField(upload_to='workspace-logos/%Y/%m/', null=True, blank=True)
    cloudinary_asset = models.JSONField(default=dict, blank=True)
    location = models.CharField(max_length=120, blank=True, default='')

    class Meta:
        ordering = ['name']

    @property
    def logo_url(self):
        # The membership-checked route, never the stored path: a logo is only
        # for the people in the workspace it belongs to.
        return f'/api/workspaces/{self.id}/logo/' if (self.logo or self.cloudinary_asset) else ''


class PlanBucket(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='plan_buckets')
    project = models.ForeignKey('Project', on_delete=models.CASCADE, null=True, blank=True, related_name='plan_buckets')
    workstream = models.ForeignKey('LookupValue', on_delete=models.CASCADE, null=True, blank=True, related_name='plan_buckets')
    name = models.CharField(max_length=80)
    is_active = models.BooleanField(default=True)
    position = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [models.UniqueConstraint(fields=['workspace', 'project', 'workstream', 'name'], name='unique_scoped_plan_bucket_name')]

    def as_dict(self):
        return {'id': self.id, 'workspace_id': self.workspace_id, 'project_id': self.project_id, 'workstream_id': self.workstream_id, 'name': self.name, 'is_active': self.is_active, 'position': self.position}


class SavedView(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='saved_views')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workspace_saved_views')
    name = models.CharField(max_length=100)
    filter_value = models.CharField(max_length=300, default='all')
    search = models.CharField(max_length=200, blank=True)
    project_scope = models.CharField(max_length=80, default='all')
    # A shared view is listed for every member of the workspace; only its owner
    # can change or delete it.
    shared = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['workspace', 'user', 'name'], name='unique_saved_view_per_user')]

    def as_dict(self):
        return {'id': self.id, 'workspace_id': self.workspace_id, 'name': self.name, 'filter': self.filter_value, 'search': self.search, 'project_scope': self.project_scope, 'shared': self.shared, 'owner_id': self.user_id, 'created_at': self.created_at.isoformat()}


# Granular capabilities a membership can hold, independent of the coarse
# owner/manager/member role. Owners always have every key (never stored -
# see Membership.effective_permissions). Managers get MANAGER_DEFAULT_PERMISSIONS
# unless a per-membership override is stored; members get MEMBER_DEFAULT_PERMISSIONS
# and are not exposed for per-permission editing (spec: "Members receive minimal
# defaults", only manager grants are configurable).
PERMISSION_KEYS = (
    'create_tasks', 'edit_own_tasks', 'edit_team_tasks', 'assign_tasks',
    'create_projects', 'manage_projects',
    'create_workstreams', 'manage_workstreams',
    'use_ai', 'manage_ai_access', 'manage_ai_providers', 'comment_check_ins',
    'view_reports', 'post_memos', 'manage_requests', 'approve_leave',
    'use_copilot',
)

# The desktop assistant is deliberately not a manager default: an owner grants
# it per manager. Owners still get it because owners get every key, and members
# never do because their set is fixed.
MANAGER_DEFAULT_PERMISSION_EXCLUSIONS = frozenset({'use_copilot'})

# The manager default mirrors every capability the old coarse owner-or-manager
# ("leader") checks used to grant unconditionally, so introducing granular
# permissions changes nothing for an existing workspace until an owner
# deliberately narrows a specific manager's grant.
MANAGER_DEFAULT_PERMISSIONS = frozenset(PERMISSION_KEYS) - MANAGER_DEFAULT_PERMISSION_EXCLUSIONS
MEMBER_DEFAULT_PERMISSIONS = frozenset({'create_tasks', 'edit_own_tasks', 'use_ai', 'view_reports', 'comment_check_ins'})


def default_working_days():
    return [0, 1, 2, 3, 4]


class Membership(models.Model):
    ROLE_CHOICES = [
        ('owner', 'Owner'),
        ('manager', 'Manager'),
        ('member', 'Member'),
    ]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workspace_memberships')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='member')
    # None means "use the role default"; a list is an explicit override, only
    # meaningful (and only settable via the API) for role='manager'.
    permissions = models.JSONField(null=True, blank=True, default=None)
    # Owners and managers can choose not to check in. It is their own choice (see
    # check_in_preference), and it takes them out of the pending list, the daily
    # reminder and the check-in counts. A member never has this set.
    skips_check_ins = models.BooleanField(default=False)
    # Where this person usually works, by weekday: {"0": "office", "1": "home"}.
    # A day set by hand (WorkLocation) wins over it.
    default_locations = models.JSONField(default=dict, blank=True)
    # Capacity is workspace-scoped: the same person can work different hours in
    # different teams, and a manager's setting must not leak into another
    # workspace's workload calculations.
    daily_capacity_minutes = models.PositiveIntegerField(default=480)
    # Weekdays are stored as integers: Monday=0 through Sunday=6. Keeping the
    # schedule explicit lets weekly capacity stay derived rather than becoming a
    # second, independently editable source of truth.
    working_days = models.JSONField(default=default_working_days)
    weekly_capacity_minutes = models.PositiveIntegerField(default=2400)
    joined_at = models.DateTimeField(auto_now_add=True)
    # Full for now. The person stays in the team and keeps their work; Zuri is
    # not to hand them any more.
    no_capacity = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'user'], name='unique_workspace_member')]

    def effective_permissions(self):
        if self.role == 'owner':
            return set(PERMISSION_KEYS)
        if self.role == 'manager':
            if self.permissions is not None:
                return set(PERMISSION_KEYS) & set(self.permissions)
            return set(MANAGER_DEFAULT_PERMISSIONS)
        return set(MEMBER_DEFAULT_PERMISSIONS)

    def has_permission(self, key):
        return key in self.effective_permissions()

    def normalized_working_days(self):
        if not isinstance(self.working_days, list):
            return []
        return sorted({
            day for day in self.working_days
            if isinstance(day, int) and not isinstance(day, bool) and 0 <= day <= 6
        })

    def calculated_weekly_capacity_minutes(self):
        return self.daily_capacity_minutes * len(self.normalized_working_days())

    def save(self, *args, **kwargs):
        self.working_days = self.normalized_working_days()
        self.weekly_capacity_minutes = self.calculated_weekly_capacity_minutes()
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            kwargs['update_fields'] = set(update_fields) | {
                'working_days',
                'weekly_capacity_minutes',
            }
        return super().save(*args, **kwargs)

    def as_dict(self):
        profile = getattr(self.user, 'profile', None)
        return {
            'id': self.user_id,
            'email': self.user.email,
            'first_name': self.user.first_name,
            'last_name': self.user.last_name,
            'role': self.role,
            'permissions': sorted(self.effective_permissions()),
            'skips_check_ins': self.skips_check_ins,
            'no_capacity': self.no_capacity,
            'joined_at': self.joined_at.isoformat(),
            'avatar_url': profile.avatar_url if profile else '',
            'company': profile.company if profile else '',
            'job_role': profile.job_role if profile else '',
            'presence': profile.presence if profile else 'available',
            'daily_capacity_minutes': self.daily_capacity_minutes,
            'working_days': self.normalized_working_days(),
            'weekly_capacity_minutes': self.calculated_weekly_capacity_minutes(),
            'last_seen_at': profile.last_seen_at.isoformat() if profile and profile.last_seen_at else '',
        }


class WorkspaceInvitation(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('accepted', 'Accepted'),
        ('declined', 'Declined'),
        ('cancelled', 'Revoked'),
    ]

    # Documented default lifetime for a sent (or resent) invitation - see
    # Instruct.md invitation review: "If expiry is absent, use a documented
    # default, such as seven days." Kept as a class constant rather than a
    # stored column so tuning it never needs a migration or backfill.
    EXPIRY_DAYS = 7
    RESEND_COOLDOWN_MINUTES = 5

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='invitations')
    email = models.EmailField()
    role = models.CharField(max_length=20, choices=Membership.ROLE_CHOICES, default='member')
    invited_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workspace_invitations')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    # Unguessable secret for the public, pre-authentication preview link mailed
    # to the recipient. The primary key stays sequential and is fine for every
    # authenticated/admin lookup, but must never by itself authorize the public
    # lookup - only the token does.
    token = models.CharField(max_length=64, unique=True, default=generate_invitation_token, editable=False)
    last_sent_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['status', '-created_at']
        constraints = [
            # Scoped to 'pending' only: a workspace/email pair may have at most one
            # LIVE invitation, but history (accepted/declined/cancelled) can repeat
            # across re-invitations of a former or returning member.
            models.UniqueConstraint(fields=['workspace', 'email'], condition=models.Q(status='pending'), name='unique_pending_workspace_invitation'),
        ]

    @property
    def expires_at(self):
        return self.last_sent_at + timedelta(days=self.EXPIRY_DAYS)

    def is_expired(self):
        return self.status == 'pending' and timezone.now() >= self.expires_at

    def effective_status(self):
        return 'expired' if self.is_expired() else self.status

    def resend_available_at(self):
        return self.last_sent_at + timedelta(minutes=self.RESEND_COOLDOWN_MINUTES)

    def can_resend(self):
        return timezone.now() >= self.resend_available_at()

    def as_dict(self, include_token=False):
        data = {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'email': self.email,
            'role': self.role,
            'status': self.effective_status(),
            'invited_by': self.invited_by_id,
            'invited_by_name': self.invited_by.get_full_name() or self.invited_by.email,
            'created_at': self.created_at.isoformat(),
            'last_sent_at': self.last_sent_at.isoformat(),
            'expires_at': self.expires_at.isoformat(),
        }
        # Only handed to owners/managers (see invitation_list/invitation_resend) -
        # the same trust level as the emailed recipient, so they can share the
        # accept link manually when delivery to the invited address fails.
        if include_token:
            data['token'] = self.token
        return data

    def public_dict(self):
        return {
            'id': self.id,
            'email': self.email,
            'workspace_name': self.workspace.name,
            'role': self.role,
            'status': self.effective_status(),
            'expires_at': self.expires_at.isoformat(),
            'invited_by_name': self.invited_by.get_full_name() or self.invited_by.email,
        }


class Project(models.Model):
    STATUS_CHOICES = [
        ('planning', 'Planning'),
        ('active', 'Active'),
        ('paused', 'Paused'),
        ('completed', 'Completed'),
    ]
    CURRENCY_CHOICES = [
        ('USD', 'US Dollar'),
        ('GBP', 'British Pound'),
        ('NGN', 'Nigerian Naira'),
        ('KES', 'Kenyan Shilling'),
    ]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='projects')
    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='planning')
    due_date = models.DateField(null=True, blank=True)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    timezone = models.CharField(max_length=64, default=settings.TIME_ZONE)
    week_anchor_date = models.DateField(null=True, blank=True)
    due_soon_days = models.PositiveSmallIntegerField(default=7)
    configuration = models.JSONField(default=dict, blank=True)
    budget_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    budget_currency = models.CharField(max_length=8, choices=CURRENCY_CHOICES, default='USD')
    # Who may see and edit this board. A board belongs to the people an owner or
    # manager add to it; owners and managers see every board that is not private.
    members = models.ManyToManyField(User, blank=True, related_name='member_projects')
    # A private board is seen only by the person who made it - not by the owner.
    is_private = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['status', 'due_date', 'name']
        constraints = [models.UniqueConstraint(fields=['workspace', 'name'], name='unique_project_per_workspace')]
        indexes = [models.Index(fields=['workspace', 'status'], name='project_ws_status_idx')]

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'name': self.name,
            'description': self.description,
            'status': self.status,
            'due_date': self.due_date.isoformat() if self.due_date else None,
            'start_date': self.start_date.isoformat() if self.start_date else None,
            'end_date': self.end_date.isoformat() if self.end_date else None,
            'timezone': self.timezone,
            'week_anchor_date': self.week_anchor_date.isoformat() if self.week_anchor_date else None,
            'due_soon_days': self.due_soon_days,
            'configuration': self.configuration or {},
            'budget_amount': str(self.budget_amount) if self.budget_amount is not None else None,
            'budget_currency': self.budget_currency,
            'member_ids': list(self.members.values_list('id', flat=True)),
            'is_private': self.is_private,
            'created_at': self.created_at.isoformat(),
            'updated_at': self.updated_at.isoformat(),
        }




class ProjectResource(models.Model):
    RESOURCE_TYPES = [('person', 'Person'), ('equipment', 'Equipment'), ('supplier', 'Supplier'), ('file', 'File'), ('other', 'Other')]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='resources')
    task = models.ForeignKey('Task', on_delete=models.SET_NULL, null=True, blank=True, related_name='project_resources')
    name = models.CharField(max_length=160)
    resource_type = models.CharField(max_length=20, choices=RESOURCE_TYPES, default='person')
    role = models.CharField(max_length=160, blank=True)
    availability = models.CharField(max_length=160, blank=True)
    capacity_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    allocation_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    file_url = models.URLField(blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['resource_type', 'name']

    def as_dict(self):
        return {
            'id': self.id,
            'project_id': self.project_id,
            'task_id': self.task_id,
            'task_title': self.task.title if self.task_id else '',
            'name': self.name,
            'resource_type': self.resource_type,
            'role': self.role,
            'availability': self.availability,
            'capacity_percent': self.capacity_percent,
            'allocation_percent': self.allocation_percent,
            'file_url': self.file_url,
            'notes': self.notes,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat(),
        }


class ProjectStakeholder(models.Model):
    INFLUENCE_CHOICES = [('low', 'Low'), ('medium', 'Medium'), ('high', 'High')]
    INTEREST_CHOICES = [('low', 'Low'), ('medium', 'Medium'), ('high', 'High')]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='stakeholders')
    name = models.CharField(max_length=160)
    role = models.CharField(max_length=160, blank=True)
    email = models.EmailField(blank=True)
    influence = models.CharField(max_length=20, choices=INFLUENCE_CHOICES, default='medium')
    interest = models.CharField(max_length=20, choices=INTEREST_CHOICES, default='medium')
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def as_dict(self):
        return {
            'id': self.id,
            'project_id': self.project_id,
            'name': self.name,
            'role': self.role,
            'email': self.email,
            'influence': self.influence,
            'interest': self.interest,
            'notes': self.notes,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat(),
        }


class ProjectExpense(models.Model):
    CATEGORY_CHOICES = [('labor', 'Labor'), ('materials', 'Materials'), ('software', 'Software'), ('travel', 'Travel'), ('other', 'Other')]
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='expenses')
    name = models.CharField(max_length=160)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default='other')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    is_committed = models.BooleanField(default=False)
    incurred_on = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    receipt_url = models.URLField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-incurred_on', '-created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'project_id': self.project_id,
            'name': self.name,
            'category': self.category,
            'amount': str(self.amount),
            'is_committed': self.is_committed,
            'incurred_on': self.incurred_on.isoformat() if self.incurred_on else None,
            'notes': self.notes,
            'receipt_url': self.receipt_url,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat(),
        }


class LookupValue(models.Model):
    KIND_CHOICES = [('workstream', 'Workstream'), ('phase', 'Phase / quarter')]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='lookup_values')
    project = models.ForeignKey(Project, on_delete=models.CASCADE, null=True, blank=True, related_name='lookup_values')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=140)
    position = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    # Who may see and edit this board. A board belongs to the people an owner or
    # manager add to it; owners and managers see every board that is not private.
    members = models.ManyToManyField(User, blank=True, related_name='member_workstreams')
    # A private board is seen only by the person who made it - not by the owner.
    is_private = models.BooleanField(default=False)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['kind', 'position', 'name']
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'project', 'kind', 'slug'], name='unique_scoped_lookup_value'),
        ]
        indexes = [models.Index(fields=['workspace', 'kind', 'is_active'], name='lookup_ws_kind_active_idx')]

    def clean(self):
        if self.project_id and self.project.workspace_id != self.workspace_id:
            raise ValidationError({'project': 'Project must belong to the same workspace.'})

    def as_dict(self):
        return {'id': self.id, 'workspace_id': self.workspace_id, 'project_id': self.project_id, 'kind': self.kind, 'name': self.name, 'slug': self.slug, 'position': self.position, 'is_active': self.is_active, 'member_ids': list(self.members.values_list('id', flat=True)), 'is_private': self.is_private}




class TaskTemplate(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='task_templates')
    name = models.CharField(max_length=120)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    priority = models.CharField(max_length=20, choices=[('urgent', 'Urgent'), ('high', 'High'), ('normal', 'Normal'), ('low', 'Low')], default='normal')
    bucket = models.CharField(max_length=80, default='Backlog')
    recurrence = models.CharField(max_length=20, default='none')
    project = models.ForeignKey(Project, on_delete=models.SET_NULL, null=True, blank=True, related_name='task_templates')
    assignee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='task_templates')
    workstream = models.CharField(max_length=120, blank=True)
    labels = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_task_templates')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'name': self.name,
            'title': self.title,
            'description': self.description,
            'priority': self.priority,
            'bucket': self.bucket,
            'recurrence': self.recurrence,
            'project_id': self.project_id,
            'assignee_id': self.assignee_id,
            'workstream': self.workstream,
            'labels': self.labels or [],
            'created_by': self.created_by_id,
            'created_at': self.created_at.isoformat(),
        }


class ProjectTemplate(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='project_templates')
    name = models.CharField(max_length=120)
    project_name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    due_days = models.PositiveIntegerField(default=14)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_project_templates')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'name': self.name,
            'project_name': self.project_name,
            'description': self.description,
            'due_days': self.due_days,
            'created_by': self.created_by_id,
            'created_at': self.created_at.isoformat(),
        }

class CalendarEvent(models.Model):
    EVENT_TYPES = [
        ('meeting', 'Meeting'),
        ('focus', 'Focus time'),
        ('deadline', 'Deadline'),
        ('reminder', 'Reminder'),
    ]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='calendar_events')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    event_type = models.CharField(max_length=20, choices=EVENT_TYPES, default='meeting')
    reminder_minutes = models.PositiveIntegerField(default=15)
    reminder_sent_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_calendar_events')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['start_at', 'title']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'title': self.title,
            'description': self.description,
            'start_at': self.start_at.isoformat(),
            'end_at': self.end_at.isoformat(),
            'event_type': self.event_type,
            'reminder_minutes': self.reminder_minutes,
            'reminder_sent_at': self.reminder_sent_at.isoformat() if self.reminder_sent_at else None,
            'created_by': self.created_by_id,
        }


class CheckIn(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='check_ins')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='check_ins')
    date = models.DateField()
    completed = models.TextField(blank=True)
    next_steps = models.TextField(blank=True)
    blockers = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-date', 'user__first_name', 'user__email']
        constraints = [models.UniqueConstraint(fields=['workspace', 'user', 'date'], name='unique_daily_check_in')]

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'user_id': self.user_id,
            'user_name': self.user.get_full_name() or self.user.email,
            'user_initials': ''.join(part[0] for part in [self.user.first_name, self.user.last_name] if part).upper()[:2] or self.user.email[:2].upper(),
            'date': self.date.isoformat(),
            'completed': self.completed,
            'next_steps': self.next_steps,
            'blockers': self.blockers,
            'updated_at': self.updated_at.isoformat(),
        }


class CheckInComment(models.Model):
    """A workspace-visible discussion entry attached to one daily check-in."""
    check_in = models.ForeignKey(CheckIn, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='check_in_comments')
    body = models.TextField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']

    def as_dict(self):
        return {
            'id': self.id,
            'check_in_id': self.check_in_id,
            'author_id': self.author_id,
            'author_name': self.author.get_full_name() or self.author.email,
            'body': self.body,
            'created_at': self.created_at.isoformat(),
        }


class ChatMessage(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='chat_messages')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_messages')
    parent = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='replies')
    channel = models.CharField(max_length=80, default='general')
    message = models.TextField(max_length=4000)
    shared_documents = models.JSONField(default=list, blank=True)
    shared_files = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Null until the author rewrites the text. Attachments are fixed at send
    # time, so an edit only ever changes `message`.
    edited_at = models.DateTimeField(null=True, blank=True)
    # Set once the author deletes the message. The row stays so replies keep
    # their parent and the thread keeps its shape; deleting clears `message`,
    # the attachments and the reactions, so nothing of the original survives.
    deleted_at = models.DateTimeField(null=True, blank=True)
    # Pinning is shared state: one stamp on the message, visible to everyone in
    # the conversation, so a thread can hold any number of pins.
    pinned_at = models.DateTimeField(null=True, blank=True)
    pinned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='pinned_chat_messages')

    class Meta:
        ordering = ['created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'author_id': self.author_id,
            'author_name': self.author.get_full_name() or self.author.email,
            'parent_id': self.parent_id,
            'reply_count': self.replies.count(),
            'channel': self.channel,
            'message': '' if self.deleted_at else self.message,
            'shared_documents': [] if self.deleted_at else (self.shared_documents or []),
            'shared_files': [] if self.deleted_at else (self.shared_files or []),
            'created_at': self.created_at.isoformat(),
            'edited_at': self.edited_at.isoformat() if self.edited_at else None,
            'deleted_at': self.deleted_at.isoformat() if self.deleted_at else None,
            'pinned_at': self.pinned_at.isoformat() if self.pinned_at else None,
            'pinned_by_id': self.pinned_by_id,
        }


class ChatMessageReaction(models.Model):
    message = models.ForeignKey(ChatMessage, on_delete=models.CASCADE, related_name='reaction_rows')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_message_reactions')
    emoji = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'user', 'emoji'], name='unique_chat_message_reaction')]


class ChatMessageStar(models.Model):
    """A private favourite: only the member who starred a message ever sees it."""

    message = models.ForeignKey(ChatMessage, on_delete=models.CASCADE, related_name='star_rows')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_message_stars')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'user'], name='unique_chat_message_star')]


class ChatChannel(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='chat_channels')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_chat_channels')
    members = models.ManyToManyField(User, blank=True, related_name='private_chat_channels')
    name = models.SlugField(max_length=80)
    description = models.CharField(max_length=240, blank=True)
    is_private = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['workspace', 'name'], name='unique_workspace_chat_channel')]

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'name': self.name,
            'description': self.description,
            'is_private': self.is_private,
            'created_by': self.created_by_id,
            'member_ids': list(self.members.values_list('id', flat=True)) if self.is_private else [],
            'created_at': self.created_at.isoformat(),
        }


class DirectConversation(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='direct_conversations')
    participants = models.ManyToManyField(User, related_name='direct_conversations')
    conversation_key = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Null until someone files the chat away. This is shared state rather than a
    # per-user hide: the conversation leaves every participant's list, and only
    # an explicit restore puts it back. A new message deliberately does not.
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='archived_direct_conversations')

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['workspace', 'conversation_key'], name='unique_direct_conversation')]

    def as_dict(self, viewer=None):
        participants = list(
            self.participants
            .filter(workspace_memberships__workspace_id=self.workspace_id)
            .distinct()
        )
        others = [user for user in participants if viewer is None or user.id != viewer.id]
        title_users = others or participants
        is_self = bool(viewer and len(participants) == 1 and participants[0].id == viewer.id)
        last_message = self.messages.select_related('author').order_by('-created_at').first()
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'title': ', '.join(user.get_full_name() or user.email for user in title_users),
            'is_group': len(participants) > 2,
            'is_self': is_self,
            'participants': [
                {'id': user.id, 'name': user.get_full_name() or user.email, 'email': user.email}
                for user in participants
            ],
            'last_message': last_message.message if last_message and not last_message.deleted_at else '',
            'last_message_deleted': bool(last_message and last_message.deleted_at),
            'last_message_at': last_message.created_at.isoformat() if last_message else None,
            'is_archived': self.archived_at is not None,
            'archived_at': self.archived_at.isoformat() if self.archived_at else None,
            'created_at': self.created_at.isoformat(),
        }


class DirectMessage(models.Model):
    conversation = models.ForeignKey(DirectConversation, on_delete=models.CASCADE, related_name='messages')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='direct_messages')
    parent = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='replies')
    message = models.TextField(max_length=4000)
    shared_documents = models.JSONField(default=list, blank=True)
    shared_files = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Null until the author rewrites the text. Attachments are fixed at send
    # time, so an edit only ever changes `message`.
    edited_at = models.DateTimeField(null=True, blank=True)
    # Set once the author deletes the message. The row stays so replies keep
    # their parent and the thread keeps its shape; deleting clears `message`,
    # the attachments and the reactions, so nothing of the original survives.
    deleted_at = models.DateTimeField(null=True, blank=True)
    # Pinning is shared state: one stamp on the message, visible to everyone in
    # the conversation, so a thread can hold any number of pins.
    pinned_at = models.DateTimeField(null=True, blank=True)
    pinned_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='pinned_direct_messages')

    class Meta:
        ordering = ['created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'conversation_id': self.conversation_id,
            'author_id': self.author_id,
            'author_name': self.author.get_full_name() or self.author.email,
            'parent_id': self.parent_id,
            'reply_count': self.replies.count(),
            'message': '' if self.deleted_at else self.message,
            'shared_documents': [] if self.deleted_at else (self.shared_documents or []),
            'shared_files': [] if self.deleted_at else (self.shared_files or []),
            'created_at': self.created_at.isoformat(),
            'edited_at': self.edited_at.isoformat() if self.edited_at else None,
            'deleted_at': self.deleted_at.isoformat() if self.deleted_at else None,
            'pinned_at': self.pinned_at.isoformat() if self.pinned_at else None,
            'pinned_by_id': self.pinned_by_id,
        }


class DirectMessageReaction(models.Model):
    message = models.ForeignKey(DirectMessage, on_delete=models.CASCADE, related_name='reaction_rows')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='direct_message_reactions')
    emoji = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'user', 'emoji'], name='unique_direct_message_reaction')]


class DirectMessageStar(models.Model):
    message = models.ForeignKey(DirectMessage, on_delete=models.CASCADE, related_name='star_rows')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='direct_message_stars')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['message', 'user'], name='unique_direct_message_star')]


class DirectConversationRead(models.Model):
    """How far one participant has read a direct conversation.

    A high-water mark rather than a row per message: a message counts as read
    once this stamp has passed its created_at, so a conversation costs one row
    per participant no matter how long it gets.
    """

    conversation = models.ForeignKey(DirectConversation, on_delete=models.CASCADE, related_name='read_states')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='direct_read_states')
    last_read_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['conversation', 'user'], name='unique_direct_conversation_read')]


class ChannelReadState(models.Model):
    """How far one member has read a named channel in a workspace.

    Channels are addressed by name within a workspace, so that is what the
    watermark keys on rather than the ChatChannel row, which can be recreated.
    """

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='channel_read_states')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='channel_read_states')
    channel_name = models.CharField(max_length=80)
    last_read_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'channel_name', 'user'], name='unique_channel_read_state')]


class FollowUp(models.Model):
    STATUS_CHOICES = [('open', 'Open'), ('completed', 'Completed')]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='follow_ups')
    task = models.ForeignKey('Task', on_delete=models.SET_NULL, null=True, blank=True, related_name='follow_ups')
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_follow_ups')
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_follow_ups')
    note = models.CharField(max_length=500)
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='open')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['status', 'due_date', '-created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'task_id': self.task_id,
            'created_by': self.created_by_id,
            'assigned_to': self.assigned_to_id,
            'assigned_to_name': (self.assigned_to.get_full_name() or self.assigned_to.email) if self.assigned_to else None,
            'note': self.note,
            'due_date': self.due_date.isoformat() if self.due_date else None,
            'status': self.status,
        }


class FollowUpComment(models.Model):
    """A workspace-visible discussion entry attached to one follow-up."""
    follow_up = models.ForeignKey(FollowUp, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='follow_up_comments')
    body = models.TextField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']

    def as_dict(self):
        return {
            'id': self.id,
            'follow_up_id': self.follow_up_id,
            'author_id': self.author_id,
            'author_name': self.author.get_full_name() or self.author.email,
            'body': self.body,
            'created_at': self.created_at.isoformat(),
        }


class Milestone(models.Model):
    """A dated checkpoint on a plan. Tasks are attached to it; it is reached when every
    task on it is done, or when a leader marks it reached by hand."""
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='milestones')
    project = models.ForeignKey('Project', on_delete=models.SET_NULL, null=True, blank=True, related_name='milestones')
    title = models.CharField(max_length=200)
    due_date = models.DateField()
    notes = models.TextField(blank=True, default='')
    completed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_milestones')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['due_date', 'id']

    def as_dict(self, task_count=0, done_count=0, today=None):
        complete = bool(self.completed_at) or (task_count > 0 and done_count >= task_count)
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'project_id': self.project_id,
            'title': self.title,
            'due_date': self.due_date.isoformat(),
            'notes': self.notes,
            'task_count': task_count,
            'done_count': done_count,
            'complete': complete,
            'manually_completed': bool(self.completed_at),
            'is_late': bool(today and not complete and self.due_date < today),
        }


class Task(models.Model):
    STATUS_CHOICES = [
        ('todo', 'To do'),
        ('in_progress', 'In progress'),
        ('blocked', 'Blocked'),
        ('review', 'Review'),
        ('on_hold', 'On hold'),
        ('cancelled', 'Cancelled'),
        ('done', 'Done'),
    ]
    RECURRENCE_CHOICES = [
        ('none', 'Does not repeat'),
        ('daily', 'Daily'),
        ('weekly', 'Weekly'),
        ('monthly', 'Monthly'),
    ]
    PRIORITY_CHOICES = [
        ('urgent', 'Urgent'),
        ('high', 'High'),
        ('normal', 'Normal'),
        ('low', 'Low'),
    ]
    STATE_CHOICES = [('draft', 'Draft'), ('active', 'Active'), ('archived', 'Archived')]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='tasks', null=True, blank=True)
    # The denormalised primary assignee. `assignees` below holds the full set;
    # this field is always rewritten to whichever assignee sits at position 0, so
    # the single-owner readers (workload reports, the dashboard filters, the
    # workspace index) keep working without knowing about the join table.
    assignee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_tasks')
    supporter = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='supported_tasks')
    project_ref = models.ForeignKey(Project, on_delete=models.SET_NULL, null=True, blank=True, related_name='tasks')
    title = models.CharField(max_length=200)
    code = models.CharField(max_length=64, blank=True, default='')
    description = models.TextField(blank=True)
    assignee_name = models.CharField(max_length=120, blank=True)
    project = models.CharField(max_length=120, blank=True)
    workstream = models.CharField(max_length=120, blank=True, default='')
    phase = models.CharField(max_length=120, blank=True, default='')
    bucket = models.CharField(max_length=80, default='Backlog')
    position = models.PositiveIntegerField(default=0)
    labels = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='todo')
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default='normal')
    due_date = models.DateField(null=True, blank=True)
    start_date = models.DateField(null=True, blank=True)
    actual_completion_date = models.DateField(null=True, blank=True)
    progress_percent = models.PositiveSmallIntegerField(default=0)
    # Planning estimate, in minutes so a task cannot carry a fraction of an
    # hour. Null means nobody has estimated it, which is not the same as zero:
    # the workload card counts only what has been estimated and says so.
    estimate_minutes = models.PositiveIntegerField(null=True, blank=True)
    blocker_details = models.TextField(blank=True)
    state = models.CharField(max_length=20, choices=STATE_CHOICES, default='active')
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='archived_tasks')
    workstream_ref = models.ForeignKey(LookupValue, on_delete=models.SET_NULL, null=True, blank=True, related_name='workstream_tasks')
    phase_ref = models.ForeignKey(LookupValue, on_delete=models.SET_NULL, null=True, blank=True, related_name='phase_tasks')
    supporters = models.ManyToManyField(User, through='TaskSupporter', through_fields=('task', 'user'), related_name='task_support_roles')
    assignees = models.ManyToManyField(User, through='TaskAssignee', through_fields=('task', 'user'), related_name='assigned_task_roles', blank=True)
    recurrence = models.CharField(max_length=20, choices=RECURRENCE_CHOICES, default='none')
    blocked_by = models.ManyToManyField('self', symmetrical=False, blank=True, related_name='blocks')
    milestone = models.ForeignKey('Milestone', on_delete=models.SET_NULL, null=True, blank=True, related_name='tasks')
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['status', 'due_date', '-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['workspace', 'code'],
                condition=~models.Q(code=''),
                name='unique_task_code_per_workspace',
            ),
            models.CheckConstraint(condition=models.Q(progress_percent__gte=0, progress_percent__lte=100), name='task_progress_between_0_and_100'),
        ]
        indexes = [
            models.Index(fields=['workspace', 'state', 'due_date'], name='task_ws_state_due_idx'),
            models.Index(fields=['workspace', 'project_ref', 'status'], name='task_ws_project_status_idx'),
            models.Index(fields=['workspace', 'assignee', 'status'], name='task_ws_owner_status_idx'),
        ]

    def clean(self):
        errors = {}
        if self.start_date and self.due_date and self.due_date < self.start_date:
            errors['due_date'] = 'Target date cannot precede start date.'
        if not 0 <= self.progress_percent <= 100:
            errors['progress_percent'] = 'Progress must be between 0 and 100.'
        if self.status == 'done' and self.progress_percent != 100:
            errors['progress_percent'] = 'Completed tasks must have 100% progress.'
        if self.status == 'blocked' and not self.blocker_details.strip():
            errors['blocker_details'] = 'Blocked tasks require blocker details.'
        for field_name in ('workstream_ref', 'phase_ref'):
            value = getattr(self, field_name)
            expected_kind = 'workstream' if field_name == 'workstream_ref' else 'phase'
            if value and (value.workspace_id != self.workspace_id or value.kind != expected_kind or (value.project_id and value.project_id != self.project_ref_id)):
                errors[field_name] = f'Select a valid {expected_kind} for this task scope.'
        if self.project_ref_id and self.project_ref.workspace_id != self.workspace_id:
            errors['project_ref'] = 'Project must belong to the same workspace.'
        if errors:
            raise ValidationError(errors)

    @property
    def task_code(self):
        """Canonical public name; ``code`` remains the stored legacy field."""
        return self.code

    def assignee_users(self):
        """Every assignee, in primary-first order.

        Falls back to the denormalised ``assignee`` when there are no link rows.
        Rows created outside the API (the importer, template instantiation, an
        admin edit) only set the FK, and a reader that trusted the join table
        alone would silently see those tasks as unassigned.
        """
        users = list(self.assignees.all())
        if not users and self.assignee_id:
            users = [self.assignee]
        return users

    def _visible_dependencies(self, related_manager):
        """Dependency rows that still count, filtered in Python so a
        ``prefetch_related`` cache is reused instead of issuing a query per task."""
        return [
            task for task in related_manager.all()
            if task.state != 'archived' and task.status != 'cancelled'
        ]

    def as_dict(self):
        blocked_by = self._visible_dependencies(self.blocked_by)
        blocking = self._visible_dependencies(self.blocks)
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'assignee_id': self.assignee_id,
            'assignee_name': (self.assignee.get_full_name() or self.assignee.email) if self.assignee else self.assignee_name,
            'supporter_id': self.supporter_id,
            'supporter_name': (self.supporter.get_full_name() or self.supporter.email) if self.supporter else None,
            'title': self.title,
            'code': self.code,
            'task_code': self.code,
            'description': self.description,
            'project': self.project_ref.name if self.project_ref else self.project,
            'workstream': self.workstream,
            'phase': self.phase,
            'workstream_id': self.workstream_ref_id,
            'phase_id': self.phase_ref_id,
            'bucket': self.bucket,
            'position': self.position,
            'labels': self.labels,
            'project_id': self.project_ref_id,
            'status': self.status,
            'priority': self.priority,
            'due_date': self.due_date.isoformat() if self.due_date else None,
            'start_date': self.start_date.isoformat() if self.start_date else None,
            'actual_completion_date': self.actual_completion_date.isoformat() if self.actual_completion_date else None,
            'progress_percent': self.progress_percent,
            'estimate_minutes': self.estimate_minutes,
            'blocker_details': self.blocker_details,
            'state': self.state,
            'archived_at': self.archived_at.isoformat() if self.archived_at else None,
            'supporter_ids': [supporter.id for supporter in self.supporters.all()],
            'assignee_ids': [link.user_id for link in self.assignee_links.all()],
            'recurrence': self.recurrence,
            'completed_at': self.completed_at.isoformat() if self.completed_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'milestone_id': self.milestone_id,
            'blocked_by_ids': [task.id for task in blocked_by],
            'blocking_ids': [task.id for task in blocking],
            'is_blocked_by_dependency': any(task.status != 'done' for task in blocked_by),
        }


class TaskSupporter(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='supporter_links')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='task_supporter_links')
    added_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='added_task_supporters')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['task', 'user'], name='unique_task_supporter')]

    def clean(self):
        if self.task.workspace_id and not Membership.objects.filter(workspace_id=self.task.workspace_id, user_id=self.user_id).exists():
            raise ValidationError({'user': 'Supporter must belong to the task workspace.'})


class TaskAssignee(models.Model):
    """Who a task is assigned to. Position 0 is the primary, mirrored onto
    ``Task.assignee`` for the readers that only ever wanted one owner."""
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='assignee_links')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='task_assignee_links')
    added_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='added_task_assignees')
    position = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [models.UniqueConstraint(fields=['task', 'user'], name='unique_task_assignee')]

    def clean(self):
        if self.task.workspace_id and not Membership.objects.filter(workspace_id=self.task.workspace_id, user_id=self.user_id).exists():
            raise ValidationError({'user': 'Assignee must belong to the task workspace.'})


class TaskCodeRegistry(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='task_code_registry')
    code = models.CharField(max_length=64)
    task_id = models.PositiveBigIntegerField(null=True, blank=True)
    reserved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'code'], name='unique_reserved_task_code')]


class TaskChangeHistory(models.Model):
    task = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, related_name='change_history')
    task_code = models.CharField(max_length=64)
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT, related_name='task_change_history')
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='task_changes')
    field = models.CharField(max_length=64)
    previous_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError('Task change history is immutable.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Task change history is immutable.')

    def as_dict(self):
        return {'id': self.id, 'task_id': self.task_id, 'task_code': self.task_code, 'actor_id': self.actor_id, 'actor_name': (self.actor.get_full_name() or self.actor.email) if self.actor else 'System', 'field': self.field, 'previous_value': self.previous_value, 'new_value': self.new_value, 'created_at': self.created_at.isoformat()}


class RiskIssue(models.Model):
    KIND_CHOICES = [('risk', 'Risk'), ('issue', 'Issue')]
    SEVERITY_CHOICES = [('low', 'Low'), ('medium', 'Medium'), ('high', 'High'), ('critical', 'Critical')]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='risks_and_issues')
    project = models.ForeignKey(Project, on_delete=models.CASCADE, null=True, blank=True, related_name='risks_and_issues')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    title = models.CharField(max_length=200)
    detail = models.TextField(blank=True)
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES, default='medium')
    likelihood = models.PositiveSmallIntegerField(null=True, blank=True)
    impact = models.PositiveSmallIntegerField(null=True, blank=True)
    mitigation = models.TextField(blank=True)
    escalation = models.TextField(blank=True)
    status = models.CharField(max_length=30, default='open')
    owner = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='owned_risks_and_issues')
    owner_name = models.CharField(max_length=120, blank=True)
    due_date = models.DateField(null=True, blank=True)
    task = models.ForeignKey(Task, on_delete=models.SET_NULL, null=True, blank=True, related_name='risks_and_issues')
    expense = models.ForeignKey(ProjectExpense, on_delete=models.SET_NULL, null=True, blank=True, related_name='risks_and_issues')
    archived_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_risks_and_issues')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['kind', '-severity', 'due_date', '-created_at']
        indexes = [models.Index(fields=['workspace', 'project', 'kind', 'archived_at'], name='risk_scope_kind_archive_idx')]

    def clean(self):
        if self.project_id and self.project.workspace_id != self.workspace_id:
            raise ValidationError({'project': 'Project must belong to the same workspace.'})

    def as_dict(self):
        return {'id': self.id, 'workspace_id': self.workspace_id, 'project_id': self.project_id, 'kind': self.kind, 'title': self.title, 'detail': self.detail, 'severity': self.severity, 'likelihood': self.likelihood, 'impact': self.impact, 'mitigation': self.mitigation, 'escalation': self.escalation, 'status': self.status, 'owner_id': self.owner_id, 'owner': (self.owner.get_full_name() or self.owner.email) if self.owner else self.owner_name, 'due': self.due_date.isoformat() if self.due_date else None, 'due_date': self.due_date.isoformat() if self.due_date else None, 'task_id': self.task_id, 'task_title': self.task.title if self.task_id else '', 'expense_id': self.expense_id, 'expense_name': self.expense.name if self.expense_id else '', 'archived_at': self.archived_at.isoformat() if self.archived_at else None, 'created_at': self.created_at.isoformat(), 'updated_at': self.updated_at.isoformat()}


class TaskComment(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='task_comments')
    body = models.TextField(max_length=4000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'task_id': self.task_id,
            'author_id': self.author_id,
            'author_name': self.author.get_full_name() or self.author.email,
            'body': self.body,
            'created_at': self.created_at.isoformat(),
        }


class TaskSubtask(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='subtasks')
    title = models.CharField(max_length=200)
    completed = models.BooleanField(default=False)
    assignee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_subtasks')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['completed', 'created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'task_id': self.task_id,
            'title': self.title,
            'completed': self.completed,
            'assignee_id': self.assignee_id,
            'assignee_name': self.assignee.get_full_name() if self.assignee else None,
        }


class TaskAttachment(models.Model):
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name='attachments')
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='task_attachments')
    file = models.FileField(upload_to='task-attachments/%Y/%m/')
    original_name = models.CharField(max_length=255)
    # Locates the durable Cloudinary copy: public_id, resource_type, type,
    # version, format. Empty when the file only ever landed on local disk.
    cloudinary_asset = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'task_id': self.task_id,
            'original_name': self.original_name,
            'file_url': f'/api/attachments/{self.id}/download/',
            'uploaded_by': self.uploaded_by.get_full_name() if self.uploaded_by else 'Unknown user',
            'created_at': self.created_at.isoformat(),
        }


class WorkspaceNotification(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='notifications')
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workspace_notifications')
    kind = models.CharField(max_length=40)
    title = models.CharField(max_length=200)
    body = models.CharField(max_length=500, blank=True)
    target_type = models.CharField(max_length=40, blank=True)
    target_id = models.CharField(max_length=80, blank=True)
    # Stable grouping key (e.g. "task:42") so a future digest can collapse
    # several manager-activity notifications about one record into one line.
    group_key = models.CharField(max_length=255, blank=True, default='')
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Unread first, then newest. The NULLS FIRST is not decorative: unread
        # means read_at IS NULL, and plain ascending order sorts nulls LAST on
        # PostgreSQL, so without it production listed read notifications above
        # unread ones while SQLite did the opposite.
        ordering = [models.F('read_at').asc(nulls_first=True), '-created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'kind': self.kind,
            'title': self.title,
            'body': self.body,
            'target_type': self.target_type,
            'target_id': self.target_id,
            'group_key': self.group_key,
            'read': self.read_at is not None,
            'created_at': self.created_at.isoformat(),
        }


class ActivityEvent(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='activity_events')
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='workspace_activity_events')
    related_users = models.ManyToManyField(User, related_name='related_workspace_activity_events', blank=True)
    kind = models.CharField(max_length=40)
    message = models.CharField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'actor_id': self.actor_id,
            'actor_name': self.actor.get_full_name() if self.actor else 'System',
            'kind': self.kind,
            'message': self.message,
            'created_at': self.created_at.isoformat(),
        }


class AuditLog(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='audit_logs')
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='workspace_audit_logs')
    action = models.CharField(max_length=60)
    target_type = models.CharField(max_length=60)
    target_id = models.CharField(max_length=80, blank=True)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'actor_name': self.actor.get_full_name() if self.actor else 'System',
            'action': self.action,
            'target_type': self.target_type,
            'target_id': self.target_id,
            'details': self.details,
            'created_at': self.created_at.isoformat(),
        }


class NotificationPreference(models.Model):
    NOTIFICATION_SOUND_CHOICES = [
        ('chime', 'Chime'),
        ('bell', 'Bell'),
        ('pop', 'Pop'),
        ('pulse', 'Pulse'),
    ]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='notification_preferences')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workspace_notification_preferences')
    mentions = models.BooleanField(default=True)
    direct_messages = models.BooleanField(default=True)
    channel_messages = models.BooleanField(default=True)
    task_updates = models.BooleanField(default=True)
    calendar_reminders = models.BooleanField(default=True)
    notification_sound = models.BooleanField(default=True)
    notification_sound_name = models.CharField(max_length=16, choices=NOTIFICATION_SOUND_CHOICES, default='chime')
    notification_volume = models.PositiveSmallIntegerField(default=70)
    # Manager activity: owners/managers are notified when teammates create,
    # complete, delete, or materially update shared records. Default on so
    # oversight is not silently lost, but each leader can opt out.
    manager_activity = models.BooleanField(default=True)
    quiet_start = models.TimeField(null=True, blank=True)
    quiet_end = models.TimeField(null=True, blank=True)
    quiet_timezone = models.CharField(max_length=64, default='UTC')
    reminders_snoozed_until = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'user'], name='unique_notification_preference_per_user')]

    def quiet_now(self, now=None):
        if self.quiet_start is None or self.quiet_end is None or self.quiet_start == self.quiet_end:
            return False
        local_time = (now or timezone.now()).astimezone(ZoneInfo(self.quiet_timezone)).time().replace(tzinfo=None)
        if self.quiet_start < self.quiet_end:
            return self.quiet_start <= local_time < self.quiet_end
        return local_time >= self.quiet_start or local_time < self.quiet_end

    def reminder_snoozed(self, now=None):
        return bool(self.reminders_snoozed_until and self.reminders_snoozed_until > (now or timezone.now()))

    def as_dict(self):
        return {
            'mentions': self.mentions,
            'direct_messages': self.direct_messages,
            'channel_messages': self.channel_messages,
            'task_updates': self.task_updates,
            'calendar_reminders': self.calendar_reminders,
            'notification_sound': self.notification_sound,
            'notification_sound_name': self.notification_sound_name,
            'notification_volume': self.notification_volume,
            'manager_activity': self.manager_activity,
            'quiet_start': self.quiet_start.strftime('%H:%M') if self.quiet_start else None,
            'quiet_end': self.quiet_end.strftime('%H:%M') if self.quiet_end else None,
            'quiet_timezone': self.quiet_timezone,
            'reminders_snoozed_until': self.reminders_snoozed_until.isoformat() if self.reminders_snoozed_until else None,
        }


class PushSubscription(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_subscriptions')
    endpoint = models.URLField(max_length=500, unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    def as_dict(self):
        return {'id': self.id, 'endpoint': self.endpoint, 'created_at': self.created_at.isoformat()}


class UserProfile(models.Model):
    PRESENCE_CHOICES = [
        ('available', 'Available'),
        ('busy', 'Busy'),
        ('away', 'Away'),
        ('offline', 'Offline'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    avatar = models.ImageField(upload_to='avatars/%Y/%m/', null=True, blank=True)
    cloudinary_asset = models.JSONField(default=dict, blank=True)
    company = models.CharField(max_length=150, blank=True)
    job_role = models.CharField(max_length=150, blank=True)
    presence = models.CharField(max_length=20, choices=PRESENCE_CHOICES, default='available')
    presence_updated_at = models.DateTimeField(null=True, blank=True)
    # Observed activity, stamped by LastSeenMiddleware - distinct from presence,
    # which is whatever the member last chose for themselves and can sit on
    # "available" for days after they stop using the app.
    last_seen_at = models.DateTimeField(null=True, blank=True)
    # The denominator behind "My workload" on My tasks. Minutes again, and a
    # default week of 40 hours rather than a magic number in the view.
    weekly_capacity_minutes = models.PositiveIntegerField(default=2400)
    default_workspace = models.ForeignKey(Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name='default_for_profiles')
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def avatar_url(self):
        return f'/api/users/{self.user_id}/avatar/' if (self.avatar or self.cloudinary_asset) else ''


class WorkspaceSetting(models.Model):
    workspace = models.OneToOneField(Workspace, on_delete=models.CASCADE, related_name='settings')
    due_soon_days = models.PositiveIntegerField(default=7)
    stale_days = models.PositiveIntegerField(default=14)
    kpi_targets = models.JSONField(default=dict, blank=True)
    ai_enabled = models.BooleanField(default=False)
    ai_user_ids = models.JSONField(default=list, blank=True)
    ai_model = models.CharField(max_length=120, blank=True, default='')
    ai_default_provider = models.CharField(max_length=30, default='openai')
    ai_enabled_providers = models.JSONField(default=list, blank=True)
    ai_provider_config = models.JSONField(default=dict, blank=True)
    # Messages one person may send Zuri in a day; 0 is no limit. Owners are never held to it.
    ai_daily_limit = models.PositiveIntegerField(default=0)
    screen_sharing_enabled = models.BooleanField(default=False)
    screen_capture_interval_seconds = models.PositiveSmallIntegerField(default=60)
    screen_capture_retention_days = models.PositiveSmallIntegerField(default=7)
    screen_sharing_policy = models.TextField(default='Screen sharing is optional and starts only after the employee accepts a request and chooses a screen or window in the browser. WorkSpace captures screenshots only while sharing is active, never captures audio or webcam data, and lets the employee stop at any time. Authorised workspace leaders can view, download, or delete captures; every such action is audited. Captures expire automatically after the configured retention period.')
    screen_sharing_policy_version = models.PositiveIntegerField(default=1)
    check_in_reminder_hour = models.PositiveSmallIntegerField(default=9)
    # Optional hybrid policy: weekdays (Monday=0) people are expected in the office.
    # Empty means no policy. It is also what an unset day is assumed to be.
    office_days = models.JSONField(default=list, blank=True)
    ai_struggles = models.JSONField(default=list, blank=True)
    # What each person handles, keyed by user id, for Zuri to allocate work by.
    ai_member_notes = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def as_dict(self):
        return {
            'workspace_id': self.workspace_id,
            'due_soon_days': self.due_soon_days,
            'stale_days': self.stale_days,
            'kpi_targets': self.kpi_targets or {},
            'ai_enabled': self.ai_enabled,
            'ai_user_ids': self.ai_user_ids or [],
            'ai_model': self.ai_model,
            'ai_default_provider': self.ai_default_provider,
            'ai_enabled_providers': self.ai_enabled_providers or [],
            'ai_daily_limit': self.ai_daily_limit,
            'screen_sharing_enabled': self.screen_sharing_enabled,
            'screen_capture_interval_seconds': self.screen_capture_interval_seconds,
            'screen_capture_retention_days': self.screen_capture_retention_days,
            'screen_sharing_policy': self.screen_sharing_policy,
            'screen_sharing_policy_version': self.screen_sharing_policy_version,
            'check_in_reminder_hour': self.check_in_reminder_hour,
            'ai_struggles': self.ai_struggles or [],
            'updated_at': self.updated_at.isoformat(),
        }


class AiAction(models.Model):
    """A confirmed, idempotent workspace change proposed by Zuri.

    Provider output is never authoritative. The server stores only validated
    action arguments, and execution reuses the regular task/project endpoints so
    their permission, validation, activity, and notification rules still apply.
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('executed', 'Executed'),
        ('cancelled', 'Cancelled'),
        ('failed', 'Failed'),
        ('expired', 'Expired'),
    ]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='ai_actions')
    requested_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='requested_ai_actions')
    kind = models.CharField(max_length=40)
    payload = models.JSONField(default=dict)
    summary = models.CharField(max_length=300)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    result = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['workspace', 'requested_by', 'status'], name='ai_action_ws_user_status_idx'),
        ]

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'kind': self.kind,
            'summary': self.summary,
            'status': self.status,
            'result': self.result or {},
            'error': self.error,
            'created_at': self.created_at.isoformat(),
            'expires_at': self.expires_at.isoformat(),
            'resolved_at': self.resolved_at.isoformat() if self.resolved_at else None,
        }


class AiUsage(models.Model):
    """What one person sent Zuri on one day, counted for the daily limit and the owner's usage view."""

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='ai_usage')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='ai_usage')
    day = models.DateField()
    messages = models.PositiveIntegerField(default=0)
    prompt_tokens = models.PositiveBigIntegerField(default=0)
    completion_tokens = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'user', 'day'], name='unique_ai_usage_per_user_day')]
        indexes = [models.Index(fields=['workspace', 'day'], name='ai_usage_ws_day_idx')]


class AiChatLibrary(models.Model):
    """One person's saved Zuri chats and the folders they filed them in.

    Held per person and per workspace, and only ever read back to that person: a
    chat can contain anything they asked about their work. The conversation on
    screen stays in the browser; only chats that were set aside by starting a new
    one are saved here, so they follow the person to another device.
    """

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='ai_chat_libraries')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='ai_chat_libraries')
    chats = models.JSONField(default=list, blank=True)
    folders = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'user'], name='unique_ai_chat_library_per_user')]


class ScreenShareSession(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending consent'),
        ('active', 'Active'),
        ('declined', 'Declined'),
        ('cancelled', 'Cancelled'),
        ('stopped', 'Stopped'),
        ('expired', 'Expired'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='screen_share_sessions')
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='requested_screen_share_sessions')
    employee = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='screen_share_sessions')
    employee_name = models.CharField(max_length=200)
    employee_email = models.EmailField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    message = models.CharField(max_length=500, blank=True)
    policy_text = models.TextField()
    policy_version = models.PositiveIntegerField()
    capture_interval_seconds = models.PositiveSmallIntegerField(default=60)
    capture_retention_days = models.PositiveSmallIntegerField(default=7)
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    stop_reason = models.CharField(max_length=80, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['workspace', 'status', 'created_at']), models.Index(fields=['employee', 'status'])]
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'employee'], condition=models.Q(status__in=['pending', 'active']), name='one_open_screen_share_per_employee'),
        ]

    def as_dict(self, include_capture_count=False):
        data = {
            'id': str(self.id), 'workspace_id': self.workspace_id,
            'requested_by_id': self.requested_by_id,
            'requested_by_name': (self.requested_by.get_full_name() or self.requested_by.email) if self.requested_by else 'Former member',
            'employee_id': self.employee_id, 'employee_name': self.employee_name,
            'employee_email': self.employee_email, 'status': self.status,
            'message': self.message, 'policy_text': self.policy_text,
            'policy_version': self.policy_version,
            'capture_interval_seconds': self.capture_interval_seconds,
            'capture_retention_days': self.capture_retention_days,
            'expires_at': self.expires_at.isoformat(),
            'accepted_at': self.accepted_at.isoformat() if self.accepted_at else None,
            'started_at': self.started_at.isoformat() if self.started_at else None,
            'ended_at': self.ended_at.isoformat() if self.ended_at else None,
            'last_heartbeat_at': self.last_heartbeat_at.isoformat() if self.last_heartbeat_at else None,
            'stop_reason': self.stop_reason, 'created_at': self.created_at.isoformat(),
        }
        if include_capture_count:
            annotated = getattr(self, 'capture_total', None)
            data['capture_count'] = self.captures.count() if annotated is None else annotated
        return data


class ScreenCapture(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(ScreenShareSession, on_delete=models.CASCADE, related_name='captures')
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='screen_captures')
    captured_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='screen_captures')
    image = models.ImageField(upload_to='screen-captures/%Y/%m/%d/', storage=private_screen_capture_storage)
    mime_type = models.CharField(max_length=40, default='image/jpeg')
    size = models.PositiveIntegerField()
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    captured_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ['-captured_at']
        indexes = [models.Index(fields=['workspace', 'expires_at']), models.Index(fields=['session', 'captured_at'])]

    def as_dict(self):
        return {
            'id': str(self.id), 'session_id': str(self.session_id),
            'captured_at': self.captured_at.isoformat(), 'expires_at': self.expires_at.isoformat(),
            'mime_type': self.mime_type, 'size': self.size, 'width': self.width, 'height': self.height,
            'view_url': f'/api/screen-captures/{self.id}/',
            'download_url': f'/api/screen-captures/{self.id}/?download=true',
        }


@receiver(post_delete, sender=ScreenCapture)
def delete_screen_capture_file(sender, instance, **kwargs):
    """Remove the image file whenever the row goes, including cascade deletes."""
    if not instance.image:
        return
    try:
        instance.image.delete(save=False)
    except (OSError, ValueError):
        # The row is already gone; a stranded file must not abort the delete, but it
        # is an operational leak worth surfacing rather than swallowing.
        logger.warning('Screen capture file could not be removed for %s', instance.id, exc_info=True)


class WorkspaceDocument(models.Model):
    KIND_CHOICES = [('document', 'Document'), ('presentation', 'Presentation'), ('spreadsheet', 'Spreadsheet')]
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='documents')
    title = models.CharField(max_length=200)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default='document')
    content = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='workspace_documents')
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-updated_at']

    def as_dict(self):
        return {'id': self.id, 'workspace_id': self.workspace_id, 'title': self.title, 'kind': self.kind, 'content': self.content or {}, 'created_by': self.created_by_id, 'updated_at': self.updated_at.isoformat(), 'created_at': self.created_at.isoformat()}


class WorkspaceDocumentShare(models.Model):
    PERMISSION_CHOICES = [('view', 'View'), ('comment', 'Comment'), ('edit', 'Edit')]
    document = models.ForeignKey(WorkspaceDocument, on_delete=models.CASCADE, related_name='shares')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='shared_workspace_documents')
    permission = models.CharField(max_length=12, choices=PERMISSION_CHOICES, default='view')
    shared_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='workspace_document_shares_created')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['document', 'user'], name='unique_workspace_document_share')]

    def as_dict(self):
        return {'id': self.id, 'user_id': self.user_id, 'user_name': self.user.get_full_name() or self.user.email, 'email': self.user.email, 'permission': self.permission, 'shared_by': self.shared_by_id, 'updated_at': self.updated_at.isoformat()}


class WorkspaceDocumentComment(models.Model):
    document = models.ForeignKey(WorkspaceDocument, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workspace_document_comments')
    parent = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='replies')
    body = models.TextField(max_length=4000)
    anchor = models.JSONField(default=dict, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='resolved_workspace_document_comments')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def as_dict(self):
        return {'id': self.id, 'author_id': self.author_id, 'author_name': self.author.get_full_name() or self.author.email, 'parent_id': self.parent_id, 'body': self.body, 'anchor': self.anchor or {}, 'resolved': self.resolved_at is not None, 'resolved_at': self.resolved_at.isoformat() if self.resolved_at else None, 'created_at': self.created_at.isoformat()}


class WorkspaceDocumentRevision(models.Model):
    document = models.ForeignKey(WorkspaceDocument, on_delete=models.CASCADE, related_name='revisions')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='workspace_document_revisions')
    title = models.CharField(max_length=200)
    content = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class WorkspaceFile(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='files')
    file = models.FileField(upload_to='workspace-files/%Y/%m/', blank=True)
    original_name = models.CharField(max_length=255)
    mime_type = models.CharField(max_length=160, blank=True)
    size = models.PositiveBigIntegerField(default=0)
    # Legacy columns: rows uploaded before assets became private carry a public
    # delivery URL here. They stay readable, but nothing new writes them.
    cloudinary_url = models.URLField(max_length=1000, blank=True)
    cloudinary_public_id = models.CharField(max_length=500, blank=True)
    cloudinary_asset = models.JSONField(default=dict, blank=True)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='workspace_files')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def as_dict(self):
        # Always hand out the membership-checked download route. A Cloudinary
        # link is never exposed here: the legacy ones are public, and the current
        # ones are signed per request and expire, so neither belongs in a payload
        # that gets cached or forwarded.
        return {'id': self.id, 'workspace_id': self.workspace_id, 'original_name': self.original_name, 'mime_type': self.mime_type, 'size': self.size, 'url': f'/api/workspace-files/{self.id}/download/' if (self.file or self.cloudinary_url or self.cloudinary_asset) else '', 'uploaded_by_id': self.uploaded_by_id, 'uploaded_by': self.uploaded_by.get_full_name() if self.uploaded_by else 'Unknown user', 'created_at': self.created_at.isoformat()}


class NotificationDelivery(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='notification_deliveries')
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notification_deliveries')
    kind = models.CharField(max_length=40)
    target_type = models.CharField(max_length=40, blank=True)
    target_id = models.CharField(max_length=80, blank=True)
    dedup_key = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'kind', 'dedup_key'], name='unique_notification_delivery'),
        ]

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'recipient_id': self.recipient_id,
            'kind': self.kind,
            'target_type': self.target_type,
            'target_id': self.target_id,
            'dedup_key': self.dedup_key,
            'created_at': self.created_at.isoformat(),
        }


class ImportRun(models.Model):
    MODE_CHOICES = [('preview', 'Preview'), ('commit', 'Commit')]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='import_runs')
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='import_runs')
    mode = models.CharField(max_length=20, choices=MODE_CHOICES, default='preview')
    source = models.CharField(max_length=255, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    exceptions = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'actor_id': self.actor_id,
            'mode': self.mode,
            'source': self.source,
            'summary': self.summary,
            'exceptions': self.exceptions,
            'created_at': self.created_at.isoformat(),
        }


class WorkShift(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='work_shifts')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='work_shifts')
    date = models.DateField()
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    break_started_at = models.DateTimeField(null=True, blank=True)
    break_seconds = models.PositiveIntegerField(default=0)
    break_plan_minutes = models.PositiveIntegerField(default=0)
    note = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-started_at']
        indexes = [
            models.Index(fields=['workspace', 'date']),
            models.Index(fields=['user', 'date']),
        ]
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'user'], condition=models.Q(ended_at__isnull=True), name='unique_open_work_shift'),
        ]

    @property
    def is_open(self):
        return self.ended_at is None

    @property
    def is_on_break(self):
        return self.is_open and self.break_started_at is not None

    def elapsed_break_seconds(self, now=None):
        """Accrued break time, including the break currently running."""
        total = self.break_seconds
        if self.break_started_at and self.ended_at is None:
            total += int(((now or timezone.now()) - self.break_started_at).total_seconds())
        return total

    def worked_seconds(self, now=None):
        now = now or timezone.now()
        end = self.ended_at or now
        return max(0, int((end - self.started_at).total_seconds()) - self.elapsed_break_seconds(now))

    def as_dict(self):
        now = timezone.now()
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'user_id': self.user_id,
            'user_name': self.user.get_full_name() or self.user.email,
            'date': self.date.isoformat(),
            'started_at': self.started_at.isoformat(),
            'ended_at': self.ended_at.isoformat() if self.ended_at else '',
            'break_started_at': self.break_started_at.isoformat() if self.break_started_at else '',
            'break_seconds': self.break_seconds,
            'break_plan_minutes': self.break_plan_minutes,
            'break_seconds_total': self.elapsed_break_seconds(now),
            'worked_seconds': self.worked_seconds(now),
            'is_open': self.is_open,
            'is_on_break': self.is_on_break,
            'note': self.note,
        }


class WorkspaceWebhook(models.Model):
    KIND_CHOICES = [
        ('teams', 'Microsoft Teams'),
        ('slack', 'Slack'),
        ('generic', 'Generic JSON'),
    ]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='webhooks')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default='teams')
    url = models.URLField(max_length=500)
    label = models.CharField(max_length=120, blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='created_webhooks')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def as_dict(self):
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'kind': self.kind,
            'url': self.url,
            'label': self.label,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat(),
        }


class WebhookDelivery(models.Model):
    """Queued outbound webhook post.

    Notifications enqueue rows here instead of making the HTTP call inline, so a
    slow or unreachable endpoint can never stall the request that triggered it.
    The ``deliver_webhooks`` management command drains the queue.
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('sent', 'Sent'),
        ('failed', 'Failed'),
    ]
    MAX_ATTEMPTS = 3

    webhook = models.ForeignKey(WorkspaceWebhook, on_delete=models.CASCADE, related_name='deliveries')
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='webhook_deliveries')
    kind = models.CharField(max_length=40)
    title = models.CharField(max_length=200)
    body = models.CharField(max_length=500, blank=True)
    target_type = models.CharField(max_length=40, blank=True)
    target_id = models.CharField(max_length=80, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']
        indexes = [models.Index(fields=['status', 'created_at'])]

    def as_dict(self):
        return {
            'id': self.id,
            'webhook_id': self.webhook_id,
            'kind': self.kind,
            'title': self.title,
            'status': self.status,
            'attempts': self.attempts,
            'created_at': self.created_at.isoformat(),
        }


class PersonalPlanner(models.Model):
    """A member's own day planner, private to that member.

    Deliberately not a Task. Team tasks are read by boards, reports, reminders,
    notifications and every member's My Tasks list; a "private" flag on Task
    would mean auditing all of those, and one missed queryset would put someone's
    personal list in front of the team. Here, privacy is a property of the
    queries rather than a filter everyone has to remember: these rows are
    reachable only through ``owner=request.user``.
    """

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='personal_planners')
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='personal_planners')
    name = models.CharField(max_length=120)
    position = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [models.UniqueConstraint(fields=['workspace', 'owner', 'name'], name='unique_personal_planner_name')]
        indexes = [models.Index(fields=['workspace', 'owner', 'position'])]

    def as_dict(self):
        # The list view annotates task_count; a single planner read falls back to
        # a count so the payload shape is the same either way.
        count = getattr(self, 'task_count', None)
        if count is None:
            count = self.tasks.count()
        return {
            'id': self.id,
            'workspace_id': self.workspace_id,
            'name': self.name,
            'position': self.position,
            'created_at': self.created_at.isoformat(),
            'task_count': count,
        }


class PlannerDayNote(models.Model):
    """A member's plan for one day, kept as a note under their planner.

    Not a PersonalTask on purpose: the Today ring and every planner count read
    tasks, and a note has to leave them alone. Private the same way the planner
    is - reachable only through ``owner=request.user``.
    """

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='planner_day_notes')
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='planner_day_notes')
    date = models.DateField()
    body = models.TextField()
    # The person's own notes on each block of the plan, keyed by the block's start
    # time ("09:00"), so a note stays with its block when the plan is edited.
    notes = models.JSONField(default=dict, blank=True)
    # Blocks ticked off as done (their start times), and where each block was moved
    # to on the board: {"09:00": [x, y]}. Neither counts as planner work.
    done = models.JSONField(default=list, blank=True)
    layout = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'owner', 'date'], name='unique_planner_day_note')]

    def as_dict(self):
        return {
            'date': self.date.isoformat(), 'body': self.body, 'notes': self.notes or {},
            'done': self.done or [], 'layout': self.layout or {}, 'updated_at': self.updated_at.isoformat(),
        }


class PersonalTask(models.Model):
    """One line on a member's planner."""

    planner = models.ForeignKey(PersonalPlanner, on_delete=models.CASCADE, related_name='tasks')
    # Denormalised from planner.owner on purpose. Every read is then guarded by a
    # single owner=request.user clause with no join, so the privacy of the whole
    # feature can be checked by reading one line instead of following a relation.
    # The only writer is the view layer, which takes the owner from the session.
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='personal_tasks')
    title = models.CharField(max_length=300)
    notes = models.TextField(blank=True)
    due_date = models.DateField(null=True, blank=True)
    # Always paired with due_date: a time of day is only meaningful as part of a
    # moment, so the view layer refuses one without a date rather than storing a
    # clock reading that belongs to no day.
    due_time = models.TimeField(null=True, blank=True)
    is_done = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Entered by hand, 0-100. A finished item is always 100, set by the view layer
    # when it is ticked, the same rule Task keeps for team work.
    progress_percent = models.PositiveSmallIntegerField(default=0)
    position = models.PositiveSmallIntegerField(default=0)
    # As a sticky note: its colour, where it sits on the board (null until it is
    # first moved, when the board lays it out), and whether it was put away.
    color = models.CharField(max_length=10, blank=True, default='')
    pos_x = models.IntegerField(null=True, blank=True)
    pos_y = models.IntegerField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['position', 'id']
        indexes = [models.Index(fields=['owner', 'is_done', 'due_date'])]
        constraints = [
            models.CheckConstraint(condition=models.Q(progress_percent__lte=100), name='personal_task_progress_at_most_100'),
        ]

    def as_dict(self):
        return {
            'id': self.id,
            'planner_id': self.planner_id,
            'title': self.title,
            'notes': self.notes,
            'due_date': self.due_date.isoformat() if self.due_date else '',
            # HH:MM, the way an <input type="time"> reads and writes one, so the
            # client never has to parse a server clock format to fill its field.
            'due_time': self.due_time.strftime('%H:%M') if self.due_time else '',
            'is_done': self.is_done,
            'completed_at': self.completed_at.isoformat() if self.completed_at else '',
            'progress_percent': self.progress_percent,
            'position': self.position,
            'color': self.color,
            'pos_x': self.pos_x,
            'pos_y': self.pos_y,
            'is_archived': self.archived_at is not None,
        }


class QuickNote(models.Model):
    """The one sticky note on a member's Today page, for jotting things down.
    Private: reachable only through owner=request.user."""
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='quick_notes')
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='quick_notes')
    body = models.TextField(blank=True, max_length=2000)
    color = models.CharField(max_length=10, default='yellow')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'owner'], name='unique_quick_note')]

    def as_dict(self):
        return {'body': self.body, 'color': self.color, 'updated_at': self.updated_at.isoformat()}


class Reminder(models.Model):
    """A member's "remind me about this" on a task or a chat message.

    Personal: only its owner sees it. It is delivered as an ordinary in-app
    notification the next time the owner's notifications are read once
    ``remind_at`` has passed, so it needs no scheduler and no extra service.
    ``label`` is a snapshot of what the reminder is about, so the list still
    reads sensibly if the original is later deleted.
    """
    TARGET_TYPES = [('task', 'Task'), ('chat_message', 'Channel message'), ('direct_message', 'Direct message')]
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='reminders')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='workspace_reminders')
    target_type = models.CharField(max_length=20, choices=TARGET_TYPES)
    target_id = models.PositiveIntegerField()
    label = models.CharField(max_length=200, blank=True)
    note = models.CharField(max_length=200, blank=True)
    remind_at = models.DateTimeField()
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['remind_at', 'id']
        indexes = [models.Index(fields=['user', 'workspace', 'delivered_at', 'remind_at'])]

    def as_dict(self):
        return {
            'id': self.id, 'workspace_id': self.workspace_id, 'target_type': self.target_type, 'target_id': self.target_id,
            'label': self.label, 'note': self.note, 'remind_at': self.remind_at.isoformat(),
            'delivered_at': self.delivered_at.isoformat() if self.delivered_at else None,
        }


class Memo(models.Model):
    """A company memo: one announcement to everyone in a workspace.

    It lives on the Memos page for good (until archived). For a while after it is
    posted it also shows as a banner at the top of the app, which each person can
    close for themselves without touching anyone else's view.
    """
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='memos')
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='workspace_memos')
    title = models.CharField(max_length=160)
    body = models.TextField(max_length=5000)
    # The banner stops showing at this moment; null means it never shows as a banner.
    banner_until = models.DateTimeField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    # 'request' memos ask the team for something: each person answers once and the
    # author sees who has and who has not.
    kind = models.CharField(max_length=10, default='memo')
    due_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['workspace', 'archived_at', '-created_at'])]

    def banner_active(self, now=None):
        return self.archived_at is None and self.banner_until is not None and self.banner_until > (now or timezone.now())

    def as_dict(self, dismissed_ids=frozenset()):
        author = self.author
        return {
            'id': self.id, 'workspace_id': self.workspace_id, 'title': self.title, 'body': self.body,
            'author_id': self.author_id,
            'author_name': (author.get_full_name() or author.email) if author else 'Former member',
            'created_at': self.created_at.isoformat(), 'updated_at': self.updated_at.isoformat(),
            'banner_until': self.banner_until.isoformat() if self.banner_until else None,
            'banner_active': self.banner_active(), 'dismissed': self.id in dismissed_ids,
            'archived': self.archived_at is not None,
            'kind': self.kind, 'due_date': self.due_date.isoformat() if self.due_date else None,
        }


class Article(models.Model):
    """A lasting learning article shared with a workspace."""
    DRAFT = 'draft'
    PUBLISHED = 'published'
    STATUS_CHOICES = [(DRAFT, 'Draft'), (PUBLISHED, 'Published')]

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='articles')
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='workspace_articles')
    title = models.CharField(max_length=180)
    body = models.TextField(max_length=50000)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT)
    published_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-published_at', '-created_at', '-id']
        indexes = [models.Index(fields=['workspace', 'status', '-published_at'])]

    def as_dict(self):
        author = self.author
        return {
            'id': self.id, 'workspace_id': self.workspace_id, 'title': self.title, 'body': self.body,
            'author_id': self.author_id,
            'author_name': (author.get_full_name() or author.email) if author else 'Former member',
            'status': self.status,
            'published_at': self.published_at.isoformat() if self.published_at else None,
            'created_at': self.created_at.isoformat(), 'updated_at': self.updated_at.isoformat(),
        }


class MemoResponse(models.Model):
    """One person's answer to a request memo."""
    memo = models.ForeignKey(Memo, on_delete=models.CASCADE, related_name='responses')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='memo_responses')
    note = models.TextField(blank=True, max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['memo', 'user'], name='unique_memo_response')]


class MemoDismissal(models.Model):
    """Someone closed a memo's banner. Only their own view is affected."""
    memo = models.ForeignKey(Memo, on_delete=models.CASCADE, related_name='dismissals')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='memo_dismissals')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['memo', 'user'], name='unique_memo_dismissal')]


def _person_name(user):
    return (user.get_full_name() or user.email) if user else ''


class WorkRequest(models.Model):
    """A request from a member to the people who run the workspace."""
    STATUS_CHOICES = [('pending', 'Pending'), ('approved', 'Approved'), ('declined', 'Declined'), ('cancelled', 'Cancelled')]
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='work_requests')
    requester = models.ForeignKey(User, on_delete=models.CASCADE, related_name='work_requests')
    title = models.CharField(max_length=160)
    details = models.TextField(blank=True, max_length=3000)
    needed_by = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    reviewer = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_work_requests')
    review_note = models.TextField(blank=True, max_length=1000)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['workspace', 'status', '-created_at'])]

    def as_dict(self):
        return {
            'id': self.id, 'workspace_id': self.workspace_id, 'requester_id': self.requester_id,
            'requester_name': _person_name(self.requester), 'title': self.title, 'details': self.details,
            'needed_by': self.needed_by.isoformat() if self.needed_by else None, 'status': self.status,
            'reviewer_name': _person_name(self.reviewer), 'review_note': self.review_note,
            'reviewed_at': self.reviewed_at.isoformat() if self.reviewed_at else None,
            'created_at': self.created_at.isoformat(),
        }


class LeaveRequest(models.Model):
    """Leave or an absence. Approved leave takes the person out of capacity."""
    KIND_CHOICES = [('annual', 'Annual leave'), ('sick', 'Sick leave'), ('other', 'Other absence')]
    STATUS_CHOICES = [('pending', 'Pending'), ('approved', 'Approved'), ('declined', 'Declined'), ('cancelled', 'Cancelled')]
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='leave_requests')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='leave_requests')
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default='annual')
    start_date = models.DateField()
    end_date = models.DateField()
    # Half days: the first day starts at midday, the last day ends at midday.
    start_half = models.BooleanField(default=False)
    end_half = models.BooleanField(default=False)
    note = models.TextField(blank=True, max_length=1000)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='pending')
    reviewer = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_leave_requests')
    review_note = models.TextField(blank=True, max_length=1000)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['start_date', 'id']
        indexes = [
            models.Index(fields=['workspace', 'status', 'start_date']),
            models.Index(fields=['workspace', 'user', 'start_date']),
        ]

    def day_fractions(self, working_days=(0, 1, 2, 3, 4)):
        """{date: share of the day that is off} over the person's working days."""
        from datetime import timedelta as _delta
        days = {}
        day = self.start_date
        while day <= self.end_date:
            if day.weekday() in working_days:
                share = 1.0
                if self.start_half and day == self.start_date:
                    share -= 0.5
                if self.end_half and day == self.end_date:
                    share -= 0.5
                days[day] = max(share, 0.5)
            day += _delta(days=1)
        return days

    def as_dict(self, detail=True):
        data = {
            'id': self.id, 'workspace_id': self.workspace_id, 'user_id': self.user_id,
            'user_name': _person_name(self.user),
            'start_date': self.start_date.isoformat(), 'end_date': self.end_date.isoformat(),
            'start_half': self.start_half, 'end_half': self.end_half, 'status': self.status,
        }
        if detail:
            data.update({
                'kind': self.kind, 'note': self.note, 'reviewer_name': _person_name(self.reviewer),
                'review_note': self.review_note, 'created_at': self.created_at.isoformat(),
            })
        return data


class WorkLocation(models.Model):
    """Where someone works on one day, when it differs from their usual pattern."""
    LOCATION_CHOICES = [('office', 'Office'), ('home', 'Home'), ('other', 'Other')]
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='work_locations')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='work_locations')
    date = models.DateField()
    location = models.CharField(max_length=10, choices=LOCATION_CHOICES)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['workspace', 'user', 'date'], name='unique_work_location_day')]
