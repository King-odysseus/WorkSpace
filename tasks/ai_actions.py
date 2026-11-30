import json
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.contrib.auth.models import User
from django.db.models import Case, IntegerField, Q, Value, When
from django.test import RequestFactory
from django.utils import timezone
from django.utils.text import slugify

from .board_access import is_board_member, task_board_member, visible_buckets, visible_projects, visible_tasks, visible_workstreams
from .ai_context import TASK_CHARS, calendar_rows, follow_up_rows, member_workloads, own_planner, task_detail_fields
from .models import AiAction, CalendarEvent, FollowUp, LookupValue, Membership, PersonalTask, PlanBucket, Project, Task, TaskComment, TaskSubtask, UserProfile, Workspace, WorkspaceDocument, WorkspaceSetting
from .personal_views import personal_task_detail, personal_task_list
from .memo_views import memo_list
from .article_views import article_list
from .views import plan_bucket_reorder, follow_up_detail, task_subtask_detail, task_subtask_list, tasks_in_bucket_scope, calendar_event_list, follow_up_list, lookup_value_detail, lookup_value_list, plan_bucket_detail, plan_bucket_list, task_comment_list, task_detail, task_list, project_detail, project_list


# How long a proposal waits for Confirm. People check the board before they
# agree to a long list, so it is a day rather than minutes. Permissions are
# checked again when it runs.
ACTION_TTL = timedelta(hours=24)
# What Zuri is told about its own earlier proposals.
RECENT_PROPOSAL_WINDOW = timedelta(hours=48)
MAX_RECENT_PROPOSALS = 60
SUMMARY_MAX_CHARS = 300
MAX_TASK_ASSIGNEES = 10
# Creating a board or bucket has to come before anything that is put in it.
CREATES_A_PLACE = {'workstream.create', 'bucket.create'}
# These carry their own permission rules and need none of the task checks.
ARCHIVES_A_PLACE = {'bucket.archive', 'workstream.archive'}
SELF_CONTAINED_KINDS = CREATES_A_PLACE | ARCHIVES_A_PLACE | {
    'task.comment', 'event.create', 'follow_up.create', 'follow_up.update',
    'subtask.create', 'subtask.update', 'planner.create', 'planner.update', 'bucket.reorder',
}
MAX_ESTIMATE_MINUTES = 60_000
CHANGE_KINDS = {'subtask.create', 'subtask.update', 'follow_up.update', 'planner.create', 'planner.update', 'bucket.reorder'}
TASK_RECURRENCES = {'none', 'daily', 'weekly', 'monthly'}
FOLLOW_UP_STATUSES = {'open', 'completed'}
# How many rows of each kind the snapshot carries. This is a read window, not a
# ceiling on the workspace: there is no cap on how many tasks a workspace may
# hold, and the snapshot says so in as many words (see read_window below) because
# at 80 Zuri read the number as a capacity and told a user with 68 tasks that
# only 12 more would fit. Zuri is meant to see the whole of the work, so the row
# count is high and what bounds a turn is its size in characters, which
# ai_context.task_budget sets to suit the model.
MAX_SNAPSHOT_TASKS = 1500
MAX_SNAPSHOT_PROJECTS = 100
# Tasks the question itself points at, added to the recent window. The window
# is the most recently updated tasks, so an older task the user asks about by
# name would otherwise be invisible to Zuri however plainly they named it.
MAX_SNAPSHOT_MATCHES = 100
# What the question pulls in from comments and documents. Both are read only when
# the question's own words appear in them, and clipped, so they add a few
# thousand tokens at most to a turn and nothing at all to one that names neither.
MAX_SNAPSHOT_COMMENTS = 20
MAX_SNAPSHOT_DOCUMENTS = 5
SNAPSHOT_SNIPPET_CHARS = 400
MAX_DOCUMENTS_SCANNED = 200
SNAPSHOT_STOPWORDS = {
    'about', 'after', 'again', 'all', 'also', 'always', 'and', 'any', 'are', 'can', 'could', 'delete', 'does', 'from', 'have',
    'into', 'just', 'make', 'move', 'need', 'please', 'show', 'task', 'tasks', 'that', 'the', 'them', 'then', 'there', 'these',
    'they', 'this', 'what', 'when', 'where', 'which', 'will', 'with', 'would', 'your', 'zuri',
}
# A conversation can carry a list - a week or a month of tasks, say - but a whole
# plan belongs in the spreadsheet importer, which previews every row before it
# writes anything. This is the point where Zuri stops proposing and points there.
MAX_ACTION_BATCH = 50

# A reply that sends the reader to the Confirm button. The button is drawn only
# from attached actions, so one of these without any is a dead end.
CONFIRM_PROMISE_PATTERN = re.compile(
    r'\b(?:press|click|tap|hit)\b[^.\n]{0,40}?\bconfirm\b'
    r'|\bconfirm\s+(?:these|them|all)\b'
    r'|\b(?:for|awaiting)\s+your\s+confirmation\b',
    re.IGNORECASE,
)
# What the provider is asked when it does that.
MISSING_ACTIONS_NUDGE = (
    'Your reply pointed me to a Confirm button, but its "actions" were empty, so no button appeared and nothing was prepared. '
    'Reply again with the same JSON object, putting every change you described in "actions". '
    'If you are not proposing a change right now, set "actions" to null and do not mention Confirm.'
)
MISSING_ACTIONS_NOTE = (
    'Note: no changes were attached to this reply, so it added nothing to confirm. '
    'Send "prepare those changes" to try again.'
)


def promises_confirmation(answer):
    return bool(CONFIRM_PROMISE_PATTERN.search(str(answer or '')))

# Wording a provider uses when it refuses a request over the size of the answer
# rather than the content of it. The fallback that drops the cap is offered only
# on these, so a 4xx about something else - an image the model will not take,
# above all - still reaches the retry written for it instead.
CAP_REFUSAL_MARKERS = (
    'max_tokens',
    'max tokens',
    'maximum context length',
    'output tokens',
    'reduce the length',
)


def refused_over_answer_length(exc):
    """Whether a provider's error is it refusing the size of the answer."""
    try:
        body = exc.read().decode('utf-8', 'replace').lower()
    except (AttributeError, OSError, ValueError):
        # No body on the error, which is what the tests build and what some
        # proxies return. Not knowing is not a reason to drop the cap.
        return False
    return any(marker in body for marker in CAP_REFUSAL_MARKERS)

ACTION_FIELDS = {
    'task.create': {
        'title', 'description', 'status', 'priority', 'due_date', 'start_date',
        'project_id', 'workstream_id', 'assignee_ref', 'assignee_refs', 'bucket', 'labels', 'progress_percent', 'recurrence', 'estimate_minutes', 'supporter_refs',
    },
    'task.update': {
        'task_id', 'title', 'description', 'status', 'priority', 'due_date',
        'start_date', 'project_id', 'workstream_id', 'assignee_ref', 'assignee_refs', 'bucket', 'labels',
        'progress_percent', 'blocker_details', 'recurrence', 'estimate_minutes', 'supporter_refs',
    },
    'task.delete': {'task_id'},
    'task.archive': {'task_id'},
    'project.create': {'name', 'description', 'status', 'due_date', 'start_date', 'end_date'},
    'project.update': {'project_id', 'name', 'description', 'status', 'due_date', 'start_date', 'end_date'},
    'project.delete': {'project_id'},
    'workstream.update': {'workstream_id', 'name'},
    'bucket.update': {'bucket_id', 'name'},
    'workstream.create': {'name'},
    'bucket.create': {'name', 'workstream_id', 'project_id'},
    'task.comment': {'task_id', 'body'},
    'event.create': {'title', 'description', 'start_at', 'end_at', 'event_type'},
    'follow_up.create': {'note', 'due_date', 'task_id', 'assignee_ref'},
    'follow_up.update': {'follow_up_id', 'status', 'note', 'due_date', 'assignee_ref'},
    'subtask.create': {'task_id', 'title', 'assignee_ref'},
    'subtask.update': {'subtask_id', 'title', 'completed'},
    'bucket.archive': {'bucket_id'},
    'workstream.archive': {'workstream_id'},
    'bucket.reorder': {'bucket_ids'},
    'bucket.delete': {'bucket_id', 'move_to_bucket_id'},
    'planner.create': {'title', 'notes', 'due_date'},
    'planner.update': {'item_id', 'title', 'notes', 'due_date', 'done'},
    'memo.create': {'title', 'body', 'banner_days', 'kind', 'due_date'},
    'article.create': {'title', 'body'},
}

# Deletes are permanent, so they are held to a stricter rule than every other
# action: only the workspace owner may ask Zuri for one, and the owner still has
# to press Confirm on a card that says what will be lost.
DELETE_KINDS = {'task.delete', 'project.delete', 'bucket.delete'}
# These empty or remove a board, so they run after the changes that move work off it.
REMOVES_A_PLACE = {'bucket.archive', 'workstream.archive', 'bucket.delete'}
DELETE_OWNER_ONLY_MESSAGE = 'Only the workspace owner can ask Zuri to delete. Ask the owner to do it.'

TASK_STATUSES = {'todo', 'in_progress', 'blocked', 'review', 'on_hold', 'cancelled', 'done'}
TASK_PRIORITIES = {'urgent', 'high', 'normal', 'low'}
PROJECT_STATUSES = {'planning', 'active', 'paused', 'completed'}

EMAIL_PATTERN = re.compile(r'(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+(?![\w-])')
INTERNATIONAL_PHONE_PATTERN = re.compile(r'(?<!\w)\+\d[\d\s().-]{7,}\d(?!\w)')
NORTH_AMERICAN_PHONE_PATTERN = re.compile(r'(?<!\w)\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\w)')
UK_PHONE_PATTERN = re.compile(r'(?<!\w)0\d{3,4}\s?\d{3,4}\s?\d{3,4}(?!\w)')
BARE_NUMBER_PATTERN = re.compile(r'(?<!\d)\d{10,15}(?!\d)')
SSN_PATTERN = re.compile(r'(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)')
NI_PATTERN = re.compile(r'\b[A-CEGHJ-PR-TW-Z]{2}\s?\d{6}\s?[A-D]\b', re.IGNORECASE)
# A card is written as one run of digits or in the groups printed on it. Allowing
# a space anywhere read two dates side by side as a card number.
CARD_PATTERN = re.compile(
    r'(?<![\d-])(?:\d{13,19}|\d{4}(?:[ -]\d{4}){2}[ -]\d{1,7}|\d{4}[ -]\d{6}[ -]\d{4,5})(?![\d-])'
)
# A street address is a house number, a name, then a kind of street. Matching any
# words between the two read "55 blind would likely fail the same way" as an
# address, so the name may not contain everyday words, and the endings that are
# also ordinary English ("way", "drive", "court") only count when capitalised.
_NAME_STOPWORDS = (
    'a|about|after|all|an|and|any|are|as|at|be|been|before|but|by|can|could|down|each|every|for|from|had|has|have|if|'
    'in|into|is|it|its|last|less|may|might|more|new|next|no|not|of|off|on|one|or|our|out|over|per|same|should|so|'
    'some|than|that|the|their|them|then|these|they|this|those|to|up|via|was|we|were|will|with|would|you|your'
)
_NAME_WORD = rf"(?!(?i:{_NAME_STOPWORDS})\b)[A-Za-z0-9][A-Za-z0-9'-]*\.?"
_TITLE_WORD = rf"(?!(?i:{_NAME_STOPWORDS})\b)(?:[A-Z][A-Za-z'-]*\.?|\d+(?:st|nd|rd|th))"
_HOUSE_NUMBER = r'\b\d{1,5}[A-Za-z]?,?[ \t]+'
ADDRESS_PATTERN = re.compile(
    _HOUSE_NUMBER
    + rf'(?:(?:{_NAME_WORD}[ \t]+){{1,4}}(?i:street|road|avenue|boulevard)\b'
    + rf'|(?:{_TITLE_WORD}[ \t]+){{1,4}}(?:St|ST|Rd|RD|Ave|AVE|Ln|LN|Lane|LANE|Dr|DR|Drive|DRIVE|Blvd|BLVD|Ct|CT|Court|COURT|Way|WAY)\b)'
)
# What the masked form of each kind looks like. A change that carries one back
# would write the placeholder over the real detail, so it is refused.
REDACTION_PLACEHOLDER_PATTERN = re.compile(r'\[(?:ADDRESS|EMAIL|CARD|SSN|NI|PHONE|ID)_\d+\]')
PERSONAL_TOPIC_PATTERN = re.compile(
    r'\b(?:date of birth|d\.?o\.?b\.?|passport number|national insurance|social security|ssn)\b',
    re.IGNORECASE,
)


class PrivacyBoundaryError(ValueError):
    pass


# Applied to document text only, most specific pattern first so a card number is
# not clipped into phone-shaped fragments before it is recognised. Person-facing
# labels such as "date of birth" are deliberately absent: the words are not the
# personal data, the value beside them is, and the patterns below catch it.
REDACTION_PATTERNS = (
    ('ADDRESS', ADDRESS_PATTERN),
    ('EMAIL', EMAIL_PATTERN),
    ('CARD', CARD_PATTERN),
    ('SSN', SSN_PATTERN),
    ('NI', NI_PATTERN),
    ('PHONE', INTERNATIONAL_PHONE_PATTERN),
    ('PHONE', NORTH_AMERICAN_PHONE_PATTERN),
    ('PHONE', UK_PHONE_PATTERN),
    ('ID', BARE_NUMBER_PATTERN),
)


class ActionValidationError(ValueError):
    pass


class ActionExecutionError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


PERSONAL_DATA_NAMES = {
    'ADDRESS': 'a street address',
    'EMAIL': 'an email address',
    'CARD': 'a card number',
    'SSN': 'a social security number',
    'NI': 'a national insurance number',
    'PHONE': 'a phone number',
    'ID': 'a long ID number',
}


def _is_iso_date(value):
    try:
        date.fromisoformat(value.strip())
    except ValueError:
        return False
    return True


def _find_personal_data(value):
    """``(what it is, the matching text)`` for the first personal detail, or None."""
    text = str(value or '')
    topic = PERSONAL_TOPIC_PATTERN.search(text)
    if topic:
        return 'a personal detail', topic.group(0)
    for kind, pattern in REDACTION_PATTERNS:
        for match in pattern.finditer(text):
            if not _is_iso_date(match.group(0)):
                return PERSONAL_DATA_NAMES[kind], match.group(0).strip()
    return None


class PrivacyRegistry:
    """Maps workspace identities to provider-safe placeholders and back."""

    def __init__(self, workspace_id, actor):
        self.actor = actor
        self.placeholder_to_user_id = {}
        self.user_id_to_placeholder = {}
        # The assignable roster, exposed to the provider as placeholders only.
        # Built here rather than re-queried so it can never drift from the
        # placeholder mapping used to translate a name in and out.
        self.members = []
        replacements = []
        memberships = (
            Membership.objects
            .filter(workspace_id=workspace_id)
            .select_related('user')
            .order_by('id')
        )
        for index, membership in enumerate(memberships, start=1):
            user = membership.user
            placeholder = f'[MEMBER_{index}]'
            self.placeholder_to_user_id[placeholder] = user.id
            self.user_id_to_placeholder[user.id] = placeholder
            self.members.append({
                'ref': placeholder,
                'role': membership.role,
                'is_current_user': user.id == actor.id,
                'no_capacity': membership.no_capacity,
                'daily_capacity_minutes': membership.daily_capacity_minutes,
                'weekly_capacity_minutes': membership.weekly_capacity_minutes,
            })
            values = {
                user.get_full_name(),
                user.first_name,
                user.last_name,
                user.email,
                user.username,
            }
            if user.email and '@' in user.email:
                values.add(user.email.split('@', 1)[0])
            for value in values:
                value = str(value or '').strip()
                if len(value) >= 2:
                    replacements.append((value, placeholder))
        self.replacements = sorted(replacements, key=lambda item: len(item[0]), reverse=True)
        self.actor_ref = self.user_id_to_placeholder.get(actor.id, '[CURRENT_USER]')

    def protect(self, value):
        text = str(value or '')
        for identity, placeholder in self.replacements:
            text = re.sub(
                rf'(?<!\w){re.escape(identity)}(?!\w)',
                placeholder,
                text,
                flags=re.IGNORECASE,
            )
        found = _find_personal_data(text)
        if found:
            what, detail = found
            raise PrivacyBoundaryError(
                'Zuri blocked this request because it contains personal information that cannot leave the workspace: '
                f'"{detail[:80]}" looks like {what}. Remove it and send the message again.'
            )
        return text

    def mask(self, value):
        """`redact` for callers that only want the text."""
        return self.redact(value)[0]

    def redact(self, value):
        """Replace identities and personal data with numbered placeholders.

        Only the message the user has just typed is refused for carrying personal
        data, because they can rephrase it. Everything else - earlier turns,
        workspace text, documents - is masked instead: refusing it left a chat,
        or a whole workspace, unable to use Zuri because of one line nobody was
        in a position to find.

        Returns ``(text, counts)`` where ``counts`` maps a kind such as 'EMAIL'
        to the number of replacements made.
        """
        text = str(value or '')
        for identity, placeholder in self.replacements:
            text = re.sub(
                rf'(?<!\w){re.escape(identity)}(?!\w)',
                placeholder,
                text,
                flags=re.IGNORECASE,
            )
        counts = {}

        def _substitute(match, kind):
            if _is_iso_date(match.group(0)):
                return match.group(0)
            counts[kind] = counts.get(kind, 0) + 1
            return f'[{kind}_{counts[kind]}]'

        for kind, pattern in REDACTION_PATTERNS:
            text = pattern.sub(lambda match, kind=kind: _substitute(match, kind), text)
        return text, counts

    def user_id_for_ref(self, value):
        ref = str(value or '').strip()
        if ref in {'', 'none', 'unassigned', 'no one'}:
            return None
        if ref in {'me', 'current_user', self.actor_ref}:
            return self.actor.id
        if ref in self.placeholder_to_user_id:
            return self.placeholder_to_user_id[ref]
        raise ActionValidationError('Choose a workspace member by name, "me", or "unassigned".')

    def names(self):
        """Every placeholder with the name it stands for."""
        users = User.objects.in_bulk(self.placeholder_to_user_id.values())
        return {
            placeholder: users[user_id].get_full_name() or users[user_id].email
            for placeholder, user_id in self.placeholder_to_user_id.items() if user_id in users
        }

    def expand(self, value):
        text = str(value or '')
        for placeholder, user_id in self.placeholder_to_user_id.items():
            user = User.objects.filter(id=user_id).only('first_name', 'last_name', 'email').first()
            if user is not None:
                text = text.replace(placeholder, user.get_full_name() or user.email)
        return text


def _seen_tasks(workspace_id, actor):
    """The tasks this person may see - what Zuri may read or act on for them."""
    membership = Membership.objects.filter(workspace_id=workspace_id, user=actor).first()
    return visible_tasks(Task.objects.filter(workspace_id=workspace_id), workspace_id, actor, membership)


def _seen_projects(workspace_id, actor):
    membership = Membership.objects.filter(workspace_id=workspace_id, user=actor).first()
    return visible_projects(workspace_id, actor, membership)


def _document_plain_text(value):
    """Every string inside a document's stored content, tags stripped."""
    parts = []

    def walk(node):
        if isinstance(node, str):
            parts.append(node)
        elif isinstance(node, dict):
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(value)
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', ' '.join(parts))).strip()


def _snippet_around(text, words):
    """A short stretch of `text` around the first of `words` that appears in it."""
    lowered = text.lower()
    hits = [lowered.find(word) for word in words if word in lowered]
    if not hits:
        return None
    start = max(0, min(hits) - SNAPSHOT_SNIPPET_CHARS // 4)
    return text[start:start + SNAPSHOT_SNIPPET_CHARS]


def local_zone(name):
    """The reader's time zone as their browser reports it, or the server's."""
    try:
        return ZoneInfo(str(name or settings.TIME_ZONE))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(settings.TIME_ZONE)


def build_workspace_snapshot(workspace_id, actor, registry, query='', task_chars=TASK_CHARS, zone=None):
    """Build the small, non-identifying workspace view sent to the provider."""
    workspace = Workspace.objects.filter(id=workspace_id).first()

    live_tasks = (
        _seen_tasks(workspace_id, actor)
        .exclude(state='archived')
        .select_related('assignee', 'project_ref', 'workstream_ref')
        .prefetch_related('assignees', 'supporters', 'subtasks')
    )
    # Work still open comes first, so finished work is what gives way when the
    # allowance runs out.
    closed = Case(When(status__in=['done', 'cancelled'], then=Value(1)), default=Value(0), output_field=IntegerField())
    tasks = list(live_tasks.order_by(closed, '-updated_at')[:MAX_SNAPSHOT_TASKS])
    # Words from the question, matched against titles, buckets, projects and
    # workstreams, so a task older than the recent window can still be named.
    words = [
        word for word in dict.fromkeys(re.findall(r"[a-z0-9][a-z0-9'-]{2,}", str(query or '').lower()))
        if word not in SNAPSHOT_STOPWORDS
    ][:8]
    matched = 0
    if words:
        match = Q()
        for word in words:
            match |= (
                Q(title__icontains=word) | Q(bucket__icontains=word) | Q(code__iexact=word)
                | Q(project_ref__name__icontains=word) | Q(workstream_ref__name__icontains=word)
            )
        seen = {task.id for task in tasks}
        extra = [task for task in live_tasks.filter(match).exclude(id__in=seen).order_by('-updated_at')[:MAX_SNAPSHOT_MATCHES]]
        matched = len(extra)
        # Ahead of the rest: what the question names must make the cut.
        tasks = extra + tasks
    task_rows = []
    used = 0
    for task in tasks:
        row = {
            'id': task.id,
            'code': task.code,
            'title': registry.mask(task.title),
            'status': task.status,
            'priority': task.priority,
            'due_date': task.due_date.isoformat() if task.due_date else None,
            'project_id': task.project_ref_id,
            'project': registry.mask(task.project_ref.name if task.project_ref else task.project),
            'workstream_id': task.workstream_ref_id,
            'workstream': registry.mask(task.workstream_ref.name) if task.workstream_ref else None,
            'assignee_ref': registry.user_id_to_placeholder.get(task.assignee_id) if task.assignee_id else None,
            'progress_percent': task.progress_percent,
            'bucket': registry.mask(task.bucket),
            'labels': [registry.mask(label) for label in (task.labels or [])],
            **task_detail_fields(task, registry),
        }
        used += len(json.dumps(row, separators=(',', ':')))
        if task_rows and used > task_chars:
            break
        task_rows.append(row)

    projects = _seen_projects(workspace_id, actor).order_by('name')[:MAX_SNAPSHOT_PROJECTS]
    project_rows = []
    for project in projects:
        project_rows.append({
            'id': project.id,
            'name': registry.mask(project.name),
            'status': project.status,
            'due_date': project.due_date.isoformat() if project.due_date else None,
            'start_date': project.start_date.isoformat() if project.start_date else None,
            'end_date': project.end_date.isoformat() if project.end_date else None,
        })

    # Comments and documents the question's words appear in. The text is redacted
    # rather than protected: protect() refuses personal data outright, and a stray
    # phone number in someone's comment must not stop Zuri answering about it.
    comment_rows = []
    document_rows = []
    if words:
        comment_match = Q()
        for word in words:
            comment_match |= Q(body__icontains=word)
        comments = (
            TaskComment.objects
            .filter(task_id__in=_seen_tasks(workspace_id, actor).values('id'))
            .exclude(task__state='archived')
            .filter(comment_match)
            .select_related('task')
            .order_by('-created_at')[:MAX_SNAPSHOT_COMMENTS]
        )
        for comment in comments:
            text, _ = registry.redact(comment.body)
            comment_rows.append({
                'task_id': comment.task_id,
                'task': registry.mask(comment.task.title),
                'by': registry.user_id_to_placeholder.get(comment.author_id),
                'on': comment.created_at.date().isoformat(),
                'text': text[:SNAPSHOT_SNIPPET_CHARS],
            })
        for document in WorkspaceDocument.objects.filter(workspace_id=workspace_id).order_by('-updated_at')[:MAX_DOCUMENTS_SCANNED]:
            if len(document_rows) >= MAX_SNAPSHOT_DOCUMENTS:
                break
            body = _document_plain_text(document.content)
            snippet = _snippet_around(f'{document.title}. {body}', words)
            if snippet is None:
                continue
            text, _ = registry.redact(snippet)
            document_rows.append({
                'title': registry.mask(document.title),
                'kind': document.kind,
                'updated': document.updated_at.date().isoformat(),
                'excerpt': text,
            })

    # Where work lives. A task joins a workstream (daily operations and the like)
    # through the bucket it sits in, and a bucket's name alone does not say which
    # scope it belongs to, so without these Zuri filed everything unscoped.
    seen_membership = Membership.objects.filter(workspace_id=workspace_id, user=actor).first()
    workstreams = visible_workstreams(workspace_id, actor, seen_membership).filter(is_active=True).order_by('position', 'name')
    workstream_rows = [
        {'id': item.id, 'name': registry.mask(item.name), 'project_id': item.project_id}
        for item in workstreams[:MAX_SNAPSHOT_PROJECTS]
    ]
    buckets = visible_buckets(PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True), workspace_id, actor, seen_membership).order_by('position', 'id')
    bucket_rows = [
        {
            'id': item.id,
            'name': registry.mask(item.name),
            'project_id': item.project_id,
            'workstream_id': item.workstream_id,
        }
        for item in buckets[:MAX_SNAPSHOT_PROJECTS * 4]
    ]

    # The date the provider is answering on. Without it the assistant told users
    # it could not see today's date, and any "what is overdue" or "push these to
    # next week" answer was guesswork against dates it had no anchor for.
    today = timezone.localdate()
    actor_is_owner = Membership.objects.filter(workspace_id=workspace_id, user=actor, role='owner').exists()
    workspace_location = workspace.location if actor_is_owner else None
    recent_struggles = workspace.settings.ai_struggles if actor_is_owner and hasattr(workspace, 'settings') else []
    team_capacity = (
        [
            {
                'member_ref': member['ref'],
                'daily_minutes': member.get('daily_capacity_minutes'),
                'weekly_minutes': member.get('weekly_capacity_minutes'),
            }
            for member in registry.members
        ]
        if actor_is_owner
        else None
    )
    return {
        'actor_ref': registry.actor_ref,
        'today': today.isoformat(),
        'today_weekday': today.strftime('%A'),
        'task_count': _seen_tasks(workspace_id, actor).exclude(state='archived').count(),
        'project_count': _seen_projects(workspace_id, actor).count(),
        'members': _members_with_notes(workspace_id, actor, registry, today),
        'tasks': task_rows,
        'projects': project_rows,
        'workstreams': workstream_rows,
        'comments_matching_the_question': comment_rows,
        'documents_matching_the_question': document_rows,
        'buckets': bucket_rows,
        # Named for what it is. Under the key "limits" the model read these as
        # the workspace's capacity and refused work that would have fitted.
        'read_window': {
            'tasks_included': len(task_rows),
            'tasks_matching_the_question': matched,
            'tasks_limit': MAX_SNAPSHOT_TASKS,
            'projects_limit': MAX_SNAPSHOT_PROJECTS,
            'note': (
                'How many rows this snapshot carries. It is a read window, not a '
                'capacity: no workspace is limited to this many tasks or projects, '
                'and nothing about a full window prevents creating more.'
            ),
        },
        # Location and team capacity are owner-only fields.
        'workspace_location': workspace_location,
        'team_capacity': team_capacity,
        'recent_struggles': recent_struggles,
        'actor_is_owner': actor_is_owner,
        'recent_proposals': _recent_proposals(workspace_id, actor, registry),
        'calendar': calendar_rows(workspace_id, registry, today, zone or local_zone(None)),
        'follow_ups': follow_up_rows(workspace_id, registry),
        'my_planner': own_planner(workspace_id, actor, registry, today),
    }


def _members_with_notes(workspace_id, actor, registry, today):
    """The roster, with what each person handles for those who allocate work."""
    leads = Membership.objects.filter(workspace_id=workspace_id, user=actor, role__in=['owner', 'manager']).exists()
    setting = WorkspaceSetting.objects.filter(workspace_id=workspace_id).first() if leads else None
    notes = (setting.ai_member_notes if setting else None) or {}
    titles = dict(
        UserProfile.objects.filter(user_id__in=registry.placeholder_to_user_id.values())
        .exclude(job_role='').values_list('user_id', 'job_role')
    )
    open_tasks = (
        _seen_tasks(workspace_id, actor)
        .exclude(state='archived').exclude(status__in=['done', 'cancelled'])
        .select_related('assignee')
        .prefetch_related('assignees', 'supporters')
    )
    loads = member_workloads(open_tasks, today, Membership.objects.filter(workspace_id=workspace_id))
    members = []
    for member in registry.members:
        user_id = registry.placeholder_to_user_id.get(member['ref'])
        note = notes.get(str(user_id))
        row = {**member, 'handles': registry.mask(note)} if note else dict(member)
        if user_id in loads:
            row['workload'] = loads[user_id]
        if titles.get(user_id):
            row['job_role'] = registry.mask(titles[user_id])
        members.append(row)
    return members


def _recent_proposals(workspace_id, actor, registry):
    """What became of the changes Zuri proposed to this person lately.

    The transcript only holds what was said. Without this Zuri could not tell a
    change that was applied from one that failed or was never confirmed, and it
    guessed.
    """
    now = timezone.now()
    labels = {'executed': 'applied', 'pending': 'not_confirmed_yet'}
    actions = (
        AiAction.objects
        .filter(workspace_id=workspace_id, requested_by=actor, created_at__gte=now - RECENT_PROPOSAL_WINDOW)
        .order_by('-created_at', '-id')[:MAX_RECENT_PROPOSALS]
    )
    rows = []
    for action in actions:
        status = labels.get(action.status, action.status)
        if action.status == 'pending' and action.expires_at <= now:
            status = 'expired'
        row = {'change': registry.mask(action.summary), 'status': status}
        if action.status == 'failed' and action.error:
            row['reason'] = registry.mask(action.error)
        rows.append(row)
    return rows


def action_instructions(snapshot):
    return (
        'You can help with workspace tasks and projects. Reads are answered directly from the snapshot. '
        'A workspace has no ceiling on how many tasks or projects it may hold. The snapshot\'s '
        '"read_window" says how many rows the snapshot carries, not what the workspace allows: never '
        'tell the user the workspace is full, nearly full, or caps at any number, and never refuse a '
        'create on those grounds. When the snapshot lists fewer tasks than "task_count", say you are '
        'seeing the most recently updated ones, never that the rest are missing or that there is no room. '
        'The snapshot\'s "today" is the current date in this workspace, with its weekday beside it: use them for every "today", "this week", "overdue" or "how long until" question, and work out any date the user implies from them. '
        'Never tell the user you cannot see today\'s date, and never ask them what it is. '
        'A task is overdue only when its due date is before "today"; state the date you are comparing against when you report one. '
        'For a create or update request, return strict JSON with an "answer" string and an "actions" array. '
        'For normal conversation, return strict JSON with "answer" and "actions": null. '
        'Use this exact action shape: {"answer":"...","actions":[{"kind":"task.create","arguments":{"title":"..."}}]}. '
        'Put every action field inside "arguments", including title or name. '
        'One entry per change: a request covering several tasks returns one entry each, and the user confirms them all in a single step, so never spread a list of tasks across several replies or ask the user to confirm them one at a time. '
        f'Propose at most {MAX_ACTION_BATCH} changes in one reply. '
        'When a request needs more than that, propose the first batch as actions, then say in "answer" how many are left and that the user can reply "continue" for the next batch. '
        'On "continue", skip every task whose title already appears in the snapshot or in your earlier replies and propose the next batch; never propose the same task twice. '
        'A spreadsheet to load in bulk with its own columns belongs in Import data, which previews every row before anything is written. '
        'Allowed action kinds are task.create, task.update, task.archive, task.delete, project.create, project.update, project.delete, workstream.update, bucket.update, workstream.create, bucket.create, task.comment, event.create, follow_up.create, follow_up.update, subtask.create, subtask.update, bucket.archive, workstream.archive, planner.create, planner.update, memo.create, and article.create. '
        'subtask.create takes task_id, title and optionally assignee_ref. subtask.update takes subtask_id (listed on the task) with title or completed. '
        'follow_up.update takes follow_up_id with status (open or completed), note, due_date or assignee_ref. '
        'bucket.archive takes bucket_id and workstream.archive takes workstream_id; both are refused while open tasks remain there, so propose moving or finishing those first. '
        'A task repeats when its recurrence is daily, weekly or monthly; set recurrence on task.create or task.update to make or stop a routine. '
        'planner.create (title, notes, due_date) and planner.update (item_id with title, notes, due_date or done) change the current user\'s own private planner and nobody else\'s. '
        'The snapshot lists every board the current user can see. Each task shows its description, blocker, subtasks, everyone assigned when more than one, and "repeats" for a routine such as those in Daily operations. '
        '"calendar" holds events from the past week onward, "follow_ups" the open follow-ups, and "my_planner" the current user\'s private planner and plan for today. Use my_planner only to help that person plan, and never put its contents in anything the team sees unless they ask. '
        'Read all of this before planning: check what is already scheduled, overdue, blocked, repeating or unassigned on every board. '
        'Time needed goes in estimate_minutes and people assisting go in supporter_refs, on task.create or task.update. Never write hours, a lead or assistants into a title; when a title already carries them, offer to move them into those fields and shorten the title. '
        'Give every task you create an estimate_minutes, say it is your estimate, and propose one for tasks that have none: the app assumes three hours for each of those. '
        'Each member\'s "workload" gives hours due against capacity for this week and the next three, overdue hours, and how many tasks have no date. When planning, or when someone is over capacity: spread due dates across working days and weeks so no one\'s week exceeds capacity; order by priority, fixed dates, calendar events, blockers and dependencies; set priority where it should change; and say what to defer and why. Check the sums before proposing dates. '
        'Notes go in task.comment when they are an update for the team, or in description when they say what the task is. '
        'bucket.reorder takes bucket_ids in the order wanted, all from one board. bucket.delete (owner only, permanent) takes bucket_id and, when it holds tasks, move_to_bucket_id on the same board. There is no permanent delete for a workstream: archive it. '
        'workstream.create takes name. bucket.create takes name and exactly one of workstream_id or project_id; put it before the tasks that move into it, in the same reply. A new workstream has no id until it is confirmed, so propose its buckets in a later reply. '
        'task.comment takes task_id and body. follow_up.create takes note and optionally due_date, task_id and assignee_ref. '
        'event.create takes title, start_at and end_at as YYYY-MM-DDTHH:MM in the user\'s local time (the snapshot\'s "timezone"), and optionally description and event_type (meeting, focus, deadline or reminder). Ask when a date or time is missing rather than inventing one. '
        'To give a task to several people, set assignee_refs to a list of member refs instead of assignee_ref. '
        'workstream.update renames an operations workstream and takes workstream_id and name. bucket.update renames a planner bucket and takes bucket_id (the "id" in "buckets") and name. '
        'The "bucket" of a task must be one the snapshot lists, spelled the same way; moving a task to a bucket in another workstream or project moves it there too. Create a bucket or workstream only when the user asks for one or agrees to it. '
        'A change applies only when the user presses Confirm on its card; typing "yes" or "go ahead" applies nothing, so tell them to press Confirm. '
        'The snapshot\'s "recent_proposals" records what became of your earlier changes: "applied", "failed" (with the reason), "cancelled", "expired" or "not_confirmed_yet". '
        'Trust it over your memory of the conversation when asked what happened, and never guess why a change is missing. '
        'A change marked "applied" is saved even if the user says they cannot see it: check the snapshot, tell them it is saved and to refresh WorkSpace, and do not propose it again. '
        'Text such as [PHONE_1] or [ADDRESS_1] stands for a personal detail hidden from you; never put it into an action. '
        'memo.create writes a company memo with title (short), body (plain text, no markdown) and optional banner_days (0 to 60, default 7; 0 means no banner). '
        'Set kind to "request" (with an optional due_date, YYYY-MM-DD) when the user wants to ask the team for something they must answer; otherwise leave kind out. '
        'Only owners and managers can post memos; when the user asks for a memo, draft it in full in "answer" and also return the memo.create action so they can confirm or change it. '
        'A memo goes to everyone, so never put private data, salaries or personal details in it. '
        'article.create saves a plain-text learning article draft with a title and full body. Only owners and managers with posting permission can create one. When asked to write an article, use information supplied in the conversation or workspace snapshot; do not invent company policies or processes. Put the complete draft in "answer" and return article.create so the user can confirm saving it. Confirmation saves it as a private draft only; it is not published until the user publishes it on the Articles page. Never send an article notification or claim it is published while drafting. '
        'task.archive uses task_id: it takes a task off the board but keeps it, and an owner or manager may ask for it. '
        'Prefer task.archive when the user says archive, clear, or take something off; use task.delete only when they ask to delete or remove it for good. '
        'Work lives in a project or in an operations workstream such as Daily operations, never both. The snapshot lists "workstreams" and "buckets"; '
        'a bucket with a workstream_id belongs to that workstream and one with a project_id belongs to that project, and each task shows its "workstream". '
        'When a task belongs in a workstream, set workstream_id to that workstream\'s id and bucket to one of its buckets; when the user names a workstream or one of its buckets, '
        'never leave the task unscoped, and never invent a workstream or bucket that the snapshot does not list. '
        'task.delete uses task_id and project.delete uses project_id. A delete is permanent and only the workspace owner may ask for one: '
        'the snapshot\'s "actor_is_owner" says whether the current user is the owner. When it is false, never propose a delete: say the owner has to do it. '
        'When it is true, propose one task.delete per task, and say in "answer" what will be deleted and that it cannot be undone and needs the owner\'s confirmation. '
        'The snapshot also carries "comments_matching_the_question" and "documents_matching_the_question": the comments and document excerpts whose text contains words from the question. '
        'Use them to answer what people wrote or decided, say which task or document each comes from, and say plainly when nothing in them answers it instead of guessing. '
        'To delete the tasks in a bucket, propose a task.delete for each task the snapshot shows in that bucket and workstream or project. '
        'Never delete anything the user did not clearly ask to delete.\n\n'
        'As a co-business partner, you always propose changes and never implement them yourself. '
        'Every suggested workspace change must use the existing pending action format shown above. '
        'A member whose "no_capacity" is true is full: never propose giving them a task or follow-up, leave them out of any allocation, and say who is marked full when it affects the plan. Their existing work stays theirs unless the user asks to move it. '
        'A member\'s "handles" says what they are responsible for. Suggest who should take work by that first, then by capacity and current load; where it is missing, say you are judging from their current tasks. '
        'When advising, use the workspace location and team capacity together with recent task history and remembered struggles to suggest improvements. '
        'Use recent_struggles from the workspace snapshot when advising, so past struggles shape later answers. '
        'The "actions" array is how you ask the owner to approve or reject: the app shows each entry on a card with a Confirm button, and nothing changes until it is pressed. Never claim an action has already happened. '
        'Include the actions in the same reply that describes them. A reply that describes changes but leaves "actions" empty prepares nothing and shows no button, so never mention Confirm without them and never ask permission before including them. '
        'When the user agrees to a suggestion ("yes", "go ahead", "try again", "send it"), return its actions now. '
        'Earlier replies in this conversation appear as plain text; your reply must still be the JSON object. '
        'If "recent_proposals" has no record of a change you described earlier, it was never attached: say so and attach it now. '
        'When the owner shares a recent struggle, put a short entry in a struggles array. '
        'This is remembered automatically and not a pending action the owner must confirm. '
        f'Workspace snapshot: {json.dumps(snapshot, separators=(",", ":"))}'
    )


BACKSLASH = chr(92)


def _salvage_answer(text):
    """Pull the "answer" string out of JSON that does not parse.

    A long reply can be cut off at the token cap, or carry a stray unescaped
    character, and the whole object then fails to load. The reader was shown the
    raw braces and backslash-n sequences. The answer is still in there, so read
    it out and decode its escapes; the actions after it are lost with the rest.
    Returns None when the text is not shaped like an answer object at all.
    """
    match = re.search(r'"answer"\s*:\s*"', text)
    if not match or not text.lstrip().startswith('{'):
        return None
    chars = []
    index = match.end()
    while index < len(text):
        char = text[index]
        if char == BACKSLASH and index + 1 < len(text):
            chars.append(text[index:index + 2])
            index += 2
            continue
        if char == '"':
            break
        chars.append(char)
        index += 1
    body = ''.join(chars)
    try:
        return json.loads('"' + body + '"')
    except json.JSONDecodeError:
        # A cut-off escape at the very end, or a raw control character: keep what reads.
        body = body.rstrip(BACKSLASH)
        for escaped, plain in ((BACKSLASH + 'n', '\n'), (BACKSLASH + 't', '\t'), (BACKSLASH + '"', '"')):
            body = body.replace(escaped, plain)
        return body


def _salvage_actions(text):
    """The complete action objects at the front of an "actions" array that was cut off."""
    match = re.search(r'"actions?"\s*:\s*\[', text)
    if not match:
        return []
    decoder = json.JSONDecoder()
    found = []
    index = match.end()
    while index < len(text):
        while index < len(text) and (text[index].isspace() or text[index] == ','):
            index += 1
        if index >= len(text) or text[index] != '{':
            break
        try:
            entry, index = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            break
        if isinstance(entry, dict):
            found.append(entry)
    return found


def parse_provider_response(content, registry):
    """Accept plain text for compatibility and resolve any structured actions.

    Providers drift between ``action`` and ``actions``, and put a single change
    under either, so everything here comes back as a list for the caller to
    handle in one shape. ``dropped`` counts what the batch cap left out, so the
    reply can say so rather than quietly losing the rest of a long list.
    """

    empty = {'answer': 'Zuri returned an empty response.', 'actions': [], 'dropped': 0}
    text = str(content or '').strip()
    if not text:
        return empty
    candidate = text
    if candidate.startswith('```'):
        candidate = re.sub(r'^```(?:json)?\s*|\s*```$', '', candidate, flags=re.IGNORECASE)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        start = candidate.find('{')
        end = candidate.rfind('}')
        parsed = None
        if start >= 0 and end > start:
            try:
                parsed = json.loads(candidate[start:end + 1])
            except json.JSONDecodeError:
                parsed = None
        if parsed is None:
            answer_text = _salvage_answer(candidate)
            if answer_text is None:
                return {**empty, 'answer': registry.expand(candidate)}
            # Whole actions that arrived before the reply was cut off are still
            # good: each one is complete JSON of its own and is validated like any other.
            parsed = {'answer': answer_text, 'actions': _salvage_actions(candidate)}
    if not isinstance(parsed, dict):
        return {**empty, 'answer': registry.expand(candidate)}
    answer = str(parsed.get('answer') or '').strip() or 'I prepared a workspace action for your confirmation.'
    proposed = parsed.get('actions')
    if proposed is None:
        proposed = parsed.get('action')
    if isinstance(proposed, dict):
        candidates = [proposed]
    elif isinstance(proposed, list):
        candidates = [entry for entry in proposed if isinstance(entry, dict)]
    else:
        candidates = []
    return {
        'answer': registry.expand(answer),
        'actions': candidates[:MAX_ACTION_BATCH],
        'dropped': max(0, len(candidates) - MAX_ACTION_BATCH),
        'struggles': _normalize_struggles(parsed.get('struggles')),
    }


def _clean_string(value, registry, field, max_length):
    text = registry.protect(str(value or '').strip())
    if REDACTION_PLACEHOLDER_PATTERN.search(text):
        raise ActionValidationError('A change cannot include a hidden personal detail. Edit that item directly.')
    if len(text) > max_length:
        raise ActionValidationError(f'{field.replace("_", " ").title()} is too long.')
    return text


def _normalize_struggles(value):
    """Normalize struggles from provider JSON to a list of short strings, capped at 20."""
    if value is None:
        return []
    if isinstance(value, list):
        normalized = []
        for item in value:
            if isinstance(item, str) and item.strip():
                normalized.append(item.strip())
            elif isinstance(item, dict):
                text = str(item.get('text') or item.get('title') or '').strip()
                if text:
                    normalized.append(text)
        return normalized[:20]
    if isinstance(value, str):
        text = value.strip()
        if text:
            return [text[:200]]
    return []


def _normalize_action(action):
    """Accept fields returned beside or inside an action's arguments.

    Providers occasionally put ``title`` and other documented fields at the
    action level instead of nesting every field under ``arguments``. The
    validator already owns the security boundary, so normalize only known
    fields here and leave unknown input for the existing rejection path.
    """
    if not isinstance(action, dict):
        return action
    kind = str(action.get('kind') or '').strip()
    allowed_fields = ACTION_FIELDS.get(kind)
    if not allowed_fields:
        return action

    raw_arguments = action.get('arguments')
    if not isinstance(raw_arguments, dict):
        raw_arguments = {}
    arguments = dict(raw_arguments)
    for field in allowed_fields:
        # An action's own "kind" names the action; it is never the memo's kind.
        if field == 'kind':
            continue
        if field in action and (field not in arguments or arguments[field] in (None, '')):
            arguments[field] = action[field]
    return {**action, 'arguments': arguments}


def _validate_action(action, registry, workspace_id, actor, planned_buckets=(), leaving=()):
    if not isinstance(action, dict):
        raise ActionValidationError('The proposed action is malformed.')
    kind = str(action.get('kind') or '').strip()
    if kind not in ACTION_FIELDS:
        raise ActionValidationError('That workspace action is not supported.')
    arguments = action.get('arguments') or {}
    if not isinstance(arguments, dict):
        raise ActionValidationError('The proposed action arguments are malformed.')
    unknown = set(arguments) - ACTION_FIELDS[kind]
    if unknown:
        raise ActionValidationError(f'Unsupported action fields: {", ".join(sorted(unknown))}.')

    cleaned = {}
    for field, value in arguments.items():
        if field == 'estimate_minutes':
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_ESTIMATE_MINUTES:
                raise ActionValidationError('A time estimate is a whole number of minutes.')
            cleaned[field] = value
        elif field == 'supporter_refs':
            if not isinstance(value, list) or len(value) > MAX_TASK_ASSIGNEES:
                raise ActionValidationError(f'Choose up to {MAX_TASK_ASSIGNEES} people to assist.')
            refs = [str(item or '').strip() for item in value]
            if any(registry.user_id_for_ref(ref) is None for ref in refs):
                raise ActionValidationError('Choose a workspace member by name, or "me".')
            cleaned[field] = list(dict.fromkeys(refs))
        elif field == 'bucket_ids':
            if not isinstance(value, list) or not value or any(isinstance(item, bool) or not isinstance(item, int) for item in value):
                raise ActionValidationError('Give the buckets in the order you want them.')
            cleaned[field] = list(dict.fromkeys(value))
        elif field in {'completed', 'done'}:
            if not isinstance(value, bool):
                raise ActionValidationError(f'{field.title()} must be true or false.')
            cleaned[field] = value
        elif field == 'recurrence':
            if value not in TASK_RECURRENCES:
                raise ActionValidationError('A task repeats daily, weekly, monthly or not at all.')
            cleaned[field] = value
        elif field == 'notes':
            cleaned[field] = _clean_string(value, registry, field, 4000)
        elif field == 'assignee_refs':
            if not isinstance(value, list) or not 1 <= len(value) <= MAX_TASK_ASSIGNEES:
                raise ActionValidationError(f'Choose between 1 and {MAX_TASK_ASSIGNEES} people for a task.')
            refs = [str(item or '').strip() for item in value]
            if any(registry.user_id_for_ref(ref) is None for ref in refs):
                raise ActionValidationError('Choose a workspace member by name, or "me".')
            cleaned[field] = list(dict.fromkeys(refs))
        elif field in {'start_at', 'end_at'}:
            try:
                moment = datetime.fromisoformat(str(value or '').strip())
            except ValueError:
                raise ActionValidationError('Event times must use YYYY-MM-DDTHH:MM format.')
            cleaned[field] = moment.isoformat(timespec='minutes')
        elif field == 'event_type':
            if value not in {choice[0] for choice in CalendarEvent.EVENT_TYPES}:
                raise ActionValidationError('That event type is not supported.')
            cleaned[field] = value
        elif field == 'note':
            cleaned[field] = _clean_string(value, registry, field, 500)
        elif field in {'task_id', 'project_id', 'workstream_id', 'bucket_id', 'subtask_id', 'follow_up_id', 'item_id', 'move_to_bucket_id'}:
            if value in ('', None):
                cleaned[field] = None
            elif isinstance(value, bool) or not isinstance(value, int):
                raise ActionValidationError(f'{field.replace("_", " ").title()} must be an integer.')
            else:
                cleaned[field] = value
        elif field == 'progress_percent':
            try:
                progress = int(value)
            except (TypeError, ValueError):
                raise ActionValidationError('Progress must be a whole number between 0 and 100.')
            if not 0 <= progress <= 100:
                raise ActionValidationError('Progress must be a whole number between 0 and 100.')
            cleaned[field] = progress
        elif field == 'labels':
            if not isinstance(value, list) or len(value) > 20:
                raise ActionValidationError('Labels must be a list of up to 20 values.')
            cleaned[field] = [_clean_string(label, registry, 'label', 40) for label in value]
        elif field == 'assignee_ref':
            cleaned[field] = str(value or '').strip()
            registry.user_id_for_ref(cleaned[field])
        elif field == 'kind':
            if value not in ('memo', 'request'):
                raise ActionValidationError('A memo kind must be memo or request.')
            cleaned[field] = value
        elif field == 'banner_days':
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 60:
                raise ActionValidationError('Banner days must be a whole number from 0 to 60.')
            cleaned[field] = value
        elif field == 'body':
            cleaned[field] = _clean_string(value, registry, field, 50000 if kind == 'article.create' else 4000)
            if not cleaned[field]:
                raise ActionValidationError('Article or memo text is required.')
        elif field in {'title', 'name'}:
            title_limit = 160 if kind == 'memo.create' or field == 'name' else 180 if kind == 'article.create' else 200
            if kind == 'workstream.update':
                title_limit = 120
            elif kind in {'bucket.update', 'bucket.create'}:
                title_limit = 80
            if kind == 'workstream.create':
                title_limit = 120
            elif kind.startswith('planner.'):
                title_limit = 300
            cleaned[field] = _clean_string(value, registry, field, title_limit)
            if not cleaned[field]:
                raise ActionValidationError(f'{field.title()} is required.')
        elif field in {'description', 'blocker_details'}:
            cleaned[field] = _clean_string(value, registry, field, 4000)
        elif field == 'due_date' or field == 'start_date' or field == 'end_date':
            date_value = str(value or '').strip()
            if date_value:
                try:
                    date.fromisoformat(date_value)
                except ValueError:
                    raise ActionValidationError(f'{field.replace("_", " ").title()} must use YYYY-MM-DD format.')
            cleaned[field] = date_value or None
        elif field == 'status':
            status = str(value or '').strip()
            allowed = TASK_STATUSES if kind.startswith('task.') else FOLLOW_UP_STATUSES if kind.startswith('follow_up.') else PROJECT_STATUSES
            if status not in allowed:
                raise ActionValidationError('The proposed status is invalid.')
            cleaned[field] = status
        elif field == 'priority':
            priority = str(value or '').strip()
            if priority not in TASK_PRIORITIES:
                raise ActionValidationError('The proposed priority is invalid.')
            cleaned[field] = priority
        elif field == 'bucket':
            cleaned[field] = _clean_string(value, registry, field, 80)
            if not cleaned[field]:
                raise ActionValidationError('Bucket is required.')
        else:
            raise ActionValidationError(f'Unsupported action field: {field}.')

    if kind == 'task.create' and not cleaned.get('title'):
        raise ActionValidationError('Task title is required.')
    if kind == 'memo.create' and not (cleaned.get('title') and cleaned.get('body')):
        raise ActionValidationError('A memo needs a title and text.')
    if kind == 'article.create' and not (cleaned.get('title') and cleaned.get('body')):
        raise ActionValidationError('An article needs a title and text.')
    if kind == 'task.update':
        if not cleaned.get('task_id'):
            raise ActionValidationError('Task is required.')
        if not (set(cleaned) - {'task_id'}):
            raise ActionValidationError('Choose at least one task field to update.')
    if kind in {'task.delete', 'task.archive'} and not cleaned.get('task_id'):
        raise ActionValidationError('Task is required.')
    if kind == 'project.delete' and not cleaned.get('project_id'):
        raise ActionValidationError('Project is required.')
    if kind == 'project.create' and not cleaned.get('name'):
        raise ActionValidationError('Project name is required.')
    if kind == 'project.update':
        if not cleaned.get('project_id'):
            raise ActionValidationError('Project is required.')
        if not (set(cleaned) - {'project_id'}):
            raise ActionValidationError('Choose at least one project field to update.')

    membership = Membership.objects.filter(workspace_id=workspace_id, user=actor).first()
    if membership is None:
        raise ActionValidationError('You do not belong to this workspace.')
    if kind in {'workstream.update', 'bucket.update'}:
        _validate_rename(kind, cleaned, membership, workspace_id, actor)
        return kind, cleaned
    if kind in SELF_CONTAINED_KINDS:
        _validate_addition(kind, cleaned, membership, workspace_id, actor, leaving)
        return kind, cleaned
    if 'assignee_ref' in cleaned and 'assignee_refs' in cleaned:
        raise ActionValidationError('Give either one assignee or a list of them, not both.')
    if kind in {'task.create', 'task.update'}:
        _place_task(kind, cleaned, registry, workspace_id, actor, membership, planned_buckets)
    if kind in DELETE_KINDS:
        if membership.role != 'owner':
            raise ActionValidationError(DELETE_OWNER_ONLY_MESSAGE)
        if kind == 'task.delete':
            if not _seen_tasks(workspace_id, actor).filter(id=cleaned['task_id']).exists():
                raise ActionValidationError('Task was not found in this workspace.')
        elif kind == 'bucket.delete':
            _validate_bucket_delete(cleaned, workspace_id, actor, membership, leaving)
        elif not _seen_projects(workspace_id, actor).filter(id=cleaned['project_id']).exists():
            raise ActionValidationError('Project was not found in this workspace.')
        return kind, cleaned
    if kind == 'memo.create':
        if not membership.has_permission('post_memos'):
            raise ActionValidationError('You do not have permission to post memos. Ask an owner or manager.')
        return kind, cleaned
    if kind == 'article.create':
        if membership.role not in {'owner', 'manager'} or not membership.has_permission('post_memos'):
            raise ActionValidationError('Only owners and managers with article posting permission can ask Zuri to draft an article.')
        return kind, cleaned
    if kind == 'task.archive':
        # The same rule the archive endpoint applies, said here so a refusal
        # comes before the confirm card and not after it.
        if membership.role not in {'owner', 'manager'}:
            raise ActionValidationError('Only owners and managers can archive tasks.')
        if not _seen_tasks(workspace_id, actor).filter(id=cleaned['task_id']).exclude(state='archived').exists():
            raise ActionValidationError('Task was not found in this workspace.')
        return kind, cleaned
    if kind in {'task.create', 'task.update'} and cleaned.get('workstream_id'):
        workstream = LookupValue.objects.filter(
            id=cleaned['workstream_id'], workspace_id=workspace_id, kind='workstream', is_active=True,
        ).first()
        if workstream is None:
            raise ActionValidationError('Workstream was not found in this workspace.')
        if not membership.has_permission('edit_team_tasks') and not is_board_member(actor, None, workstream):
            raise ActionValidationError('You do not have permission to set a task workstream.')
        if cleaned.get('project_id'):
            raise ActionValidationError('A task belongs to a project or to a workstream, not both.')
    if kind == 'task.create':
        if not membership.has_permission('create_tasks'):
            raise ActionValidationError('You do not have permission to create tasks.')
        if cleaned.get('project_id') and not membership.has_permission('edit_team_tasks') and not is_board_member(actor, Project.objects.filter(id=cleaned['project_id'], workspace_id=workspace_id).first()):
            raise ActionValidationError('You do not have permission to set a task project.')
        if {'assignee_ref', 'assignee_refs', 'supporter_refs'} & set(cleaned) and not membership.has_permission('assign_tasks'):
            raise ActionValidationError('You do not have permission to assign tasks.')
    elif kind == 'task.update':
        task_id = cleaned.get('task_id')
        task = _seen_tasks(workspace_id, actor).filter(id=task_id).first() if task_id else None
        if task is None:
            raise ActionValidationError('Task was not found in this workspace.')
        if not membership.has_permission('edit_team_tasks'):
            if task.assignee_id != actor.id or not membership.has_permission('edit_own_tasks'):
                raise ActionValidationError('You can only update tasks assigned to you.')
            if {'project_id', 'assignee_ref', 'assignee_refs', 'supporter_refs'} & set(cleaned):
                raise ActionValidationError('You do not have permission to change task ownership or project.')
        if {'assignee_ref', 'assignee_refs', 'supporter_refs'} & set(cleaned) and not membership.has_permission('assign_tasks'):
            raise ActionValidationError('You do not have permission to assign tasks.')
    elif kind == 'project.create' and not membership.has_permission('create_projects'):
        raise ActionValidationError('You do not have permission to create projects.')
    elif kind == 'project.update':
        if not membership.has_permission('manage_projects'):
            raise ActionValidationError('You do not have permission to update projects.')
        project_id = cleaned.get('project_id')
        if not project_id or not _seen_projects(workspace_id, actor).filter(id=project_id).exists():
            raise ActionValidationError('Project was not found in this workspace.')
    return kind, cleaned


def _validate_rename(kind, cleaned, membership, workspace_id, actor):
    if not cleaned.get('name'):
        raise ActionValidationError('A new name is required.')
    if kind == 'workstream.update':
        if not membership.has_permission('manage_workstreams'):
            raise ActionValidationError('You do not have permission to rename workstreams.')
        found = visible_workstreams(workspace_id, actor, membership).filter(
            id=cleaned.get('workstream_id'), is_active=True,
        ).exists()
        if not found:
            raise ActionValidationError('Workstream was not found in this workspace.')
        return
    if membership.role not in {'owner', 'manager'}:
        raise ActionValidationError('Only owners and managers can rename buckets.')
    buckets = PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True)
    if not visible_buckets(buckets, workspace_id, actor, membership).filter(id=cleaned.get('bucket_id')).exists():
        raise ActionValidationError('Bucket was not found in this workspace.')


def _tasks_in(workspace_id, bucket=None, workstream_id=None):
    if bucket is not None:
        tasks = tasks_in_bucket_scope(workspace_id, bucket.name, bucket.project_id, bucket.workstream_id)
    else:
        tasks = Task.objects.filter(workspace_id=workspace_id, workstream_ref_id=workstream_id)
    return tasks.exclude(state='archived')


def _open_tasks_in(workspace_id, bucket=None, workstream_id=None, leaving=()):
    tasks = _tasks_in(workspace_id, bucket, workstream_id).exclude(id__in=leaving)
    return tasks.exclude(status__in=['done', 'cancelled']).count()


def _bucket_for(workspace_id, actor, membership, bucket_id):
    buckets = PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True)
    return visible_buckets(buckets, workspace_id, actor, membership).filter(id=bucket_id).first()


def _validate_bucket_delete(cleaned, workspace_id, actor, membership, leaving):
    bucket = _bucket_for(workspace_id, actor, membership, cleaned.get('bucket_id'))
    if bucket is None:
        raise ActionValidationError('Bucket was not found in this workspace.')
    if cleaned.get('move_to_bucket_id'):
        target = _bucket_for(workspace_id, actor, membership, cleaned['move_to_bucket_id'])
        if target is None or target.id == bucket.id or (target.project_id, target.workstream_id) != (bucket.project_id, bucket.workstream_id):
            raise ActionValidationError('Move its tasks to another bucket on the same board.')
        return
    held = _tasks_in(workspace_id, bucket=bucket).exclude(id__in=leaving).count()
    if held:
        raise ActionValidationError(f'That bucket holds {held} {"task" if held == 1 else "tasks"}. Say which bucket they should move to.')


def _refuse_busy_place(count, what):
    if count:
        raise ActionValidationError(f'That {what} still has {count} open {"task" if count == 1 else "tasks"}. Move or finish them first.')


def _can_edit_task(task, membership, actor):
    return (
        membership.has_permission('edit_team_tasks') or task.assignee_id == actor.id
        or any(user.id == actor.id for user in task.assignee_users()) or task_board_member(task, actor)
    )


def _validate_change(kind, cleaned, membership, workspace_id, actor, leaving=()):
    """Archives, bucket order, subtasks, follow-up changes and the reader's own planner."""
    if kind == 'bucket.reorder':
        if membership.role not in {'owner', 'manager'}:
            raise ActionValidationError('Only owners and managers can reorder buckets.')
        wanted = cleaned.get('bucket_ids') or []
        found = [_bucket_for(workspace_id, actor, membership, item) for item in wanted]
        if not wanted or None in found:
            raise ActionValidationError('Bucket was not found in this workspace.')
        if len({(item.project_id, item.workstream_id) for item in found}) > 1:
            raise ActionValidationError('Reorder the buckets of one board at a time.')
    elif kind == 'bucket.archive':
        if membership.role not in {'owner', 'manager'}:
            raise ActionValidationError('Only owners and managers can archive buckets.')
        buckets = PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True)
        bucket = visible_buckets(buckets, workspace_id, actor, membership).filter(id=cleaned.get('bucket_id')).first()
        if bucket is None:
            raise ActionValidationError('Bucket was not found in this workspace.')
        _refuse_busy_place(_open_tasks_in(workspace_id, bucket=bucket, leaving=leaving), 'bucket')
    elif kind == 'workstream.archive':
        if not membership.has_permission('manage_workstreams'):
            raise ActionValidationError('You do not have permission to archive workstreams.')
        if not visible_workstreams(workspace_id, actor, membership).filter(id=cleaned.get('workstream_id'), is_active=True).exists():
            raise ActionValidationError('Workstream was not found in this workspace.')
        _refuse_busy_place(_open_tasks_in(workspace_id, workstream_id=cleaned['workstream_id'], leaving=leaving), 'workstream')
    elif kind == 'subtask.create':
        task = _seen_tasks(workspace_id, actor).filter(id=cleaned.get('task_id')).first()
        if task is None:
            raise ActionValidationError('Task was not found in this workspace.')
        if not cleaned.get('title'):
            raise ActionValidationError('A subtask needs a title.')
        if not _can_edit_task(task, membership, actor):
            raise ActionValidationError('You do not have permission to edit that task.')
    elif kind == 'subtask.update':
        subtask = TaskSubtask.objects.filter(
            id=cleaned.get('subtask_id'), task_id__in=_seen_tasks(workspace_id, actor).values('id'),
        ).select_related('task').first()
        if subtask is None:
            raise ActionValidationError('Subtask was not found.')
        if not {'title', 'completed'} & set(cleaned):
            raise ActionValidationError('Say what to change on the subtask.')
        if not _can_edit_task(subtask.task, membership, actor):
            raise ActionValidationError('You do not have permission to edit that task.')
    elif kind == 'follow_up.update':
        follow_up = FollowUp.objects.filter(id=cleaned.get('follow_up_id'), workspace_id=workspace_id).first()
        if follow_up is None:
            raise ActionValidationError('Follow-up was not found.')
        if len(set(cleaned) - {'follow_up_id'}) == 0:
            raise ActionValidationError('Say what to change on the follow-up.')
        if membership.role not in {'owner', 'manager'} and actor.id not in {follow_up.created_by_id, follow_up.assigned_to_id}:
            raise ActionValidationError('You do not have permission to change that follow-up.')
    elif kind == 'planner.create':
        if not cleaned.get('title'):
            raise ActionValidationError('A planner item needs a title.')
    else:
        # Only ever the reader's own: another person's item is simply not found.
        if not PersonalTask.objects.filter(id=cleaned.get('item_id'), owner=actor, planner__workspace_id=workspace_id).exists():
            raise ActionValidationError('That item is not on your planner.')
        if len(set(cleaned) - {'item_id'}) == 0:
            raise ActionValidationError('Say what to change on your planner.')


def _validate_addition(kind, cleaned, membership, workspace_id, actor, leaving=()):
    if kind in ARCHIVES_A_PLACE or kind in CHANGE_KINDS:
        _validate_change(kind, cleaned, membership, workspace_id, actor, leaving)
        return
    if kind == 'workstream.create':
        if not cleaned.get('name'):
            raise ActionValidationError('A name is required.')
        if not membership.has_permission('create_workstreams'):
            raise ActionValidationError('You do not have permission to create workstreams.')
        slug = slugify(cleaned['name'])[:140] or 'workstream'
        if LookupValue.objects.filter(workspace_id=workspace_id, project__isnull=True, kind='workstream', slug=slug).exists():
            raise ActionValidationError(f'There is already a workstream called "{cleaned["name"]}".')
        return
    if kind == 'bucket.create':
        if not cleaned.get('name'):
            raise ActionValidationError('A name is required.')
        if membership.role not in {'owner', 'manager'}:
            raise ActionValidationError('Only owners and managers can create buckets.')
        workstream_id, project_id = cleaned.get('workstream_id'), cleaned.get('project_id')
        if bool(workstream_id) == bool(project_id):
            raise ActionValidationError('A bucket belongs to one workstream or one project.')
        if workstream_id and not visible_workstreams(workspace_id, actor, membership).filter(id=workstream_id, is_active=True).exists():
            raise ActionValidationError('Workstream was not found in this workspace.')
        if project_id and not _seen_projects(workspace_id, actor).filter(id=project_id).exists():
            raise ActionValidationError('Project was not found in this workspace.')
        taken = PlanBucket.objects.filter(
            workspace_id=workspace_id, name__iexact=cleaned['name'], workstream_id=workstream_id, project_id=project_id,
        )
        if taken.exists():
            raise ActionValidationError(f'That board already has a bucket called "{cleaned["name"]}".')
        return
    if kind == 'task.comment':
        if not cleaned.get('body'):
            raise ActionValidationError('A comment needs text.')
        if not cleaned.get('task_id') or not _seen_tasks(workspace_id, actor).filter(id=cleaned['task_id']).exists():
            raise ActionValidationError('Task was not found in this workspace.')
        return
    if kind == 'event.create':
        if not all(cleaned.get(field) for field in ('title', 'start_at', 'end_at')):
            raise ActionValidationError('An event needs a title, a start time and an end time.')
        if cleaned['end_at'] <= cleaned['start_at']:
            raise ActionValidationError('End time must be after start time.')
        return
    if not cleaned.get('note'):
        raise ActionValidationError('A follow-up needs a note.')
    if cleaned.get('task_id') and not _seen_tasks(workspace_id, actor).filter(id=cleaned['task_id']).exists():
        raise ActionValidationError('Task was not found in this workspace.')


def _place_task(kind, cleaned, registry, workspace_id, actor, membership, planned_buckets=()):
    """Settle which bucket, workstream and project a task change lands in.

    A task names its bucket in words, so a misspelling used to create a stray
    bucket, and a move between boards that named only the bucket left the task
    filed under the old one, where no column drew it.
    """
    task = None
    if kind == 'task.update':
        task = _seen_tasks(workspace_id, actor).filter(id=cleaned.get('task_id')).first()
        if task is None:
            return
    current_project = task.project_ref_id if task else None
    current_workstream = task.workstream_ref_id if task else None

    if cleaned.get('bucket'):
        asked = cleaned['bucket']
        wanted = asked.casefold()
        active = PlanBucket.objects.filter(workspace_id=workspace_id, is_active=True).order_by('position', 'id')
        matches = [
            bucket for bucket in visible_buckets(active, workspace_id, actor, membership)
            if wanted in {bucket.name.casefold(), registry.mask(bucket.name).casefold()}
        ]
        # A bucket proposed earlier in the same reply will exist by the time this
        # runs, since a batch confirms in order.
        matches += [
            PlanBucket(name=planned['name'], workstream_id=planned.get('workstream_id'), project_id=planned.get('project_id'))
            for planned in planned_buckets
            if wanted == planned['name'].casefold()
        ]
        if not matches:
            # Backlog is the one bucket the app creates on demand.
            if wanted != 'backlog':
                raise ActionValidationError(
                    f'There is no bucket called "{asked}". Choose an existing bucket, or create it in the planner first.'
                )
            cleaned['bucket'] = 'Backlog'
        else:
            unscoped = [item for item in matches if not item.project_id and not item.workstream_id]
            if cleaned.get('workstream_id'):
                fitting = [item for item in matches if item.workstream_id == cleaned['workstream_id']] or unscoped
            elif cleaned.get('project_id'):
                fitting = [item for item in matches if item.project_id == cleaned['project_id']] or unscoped
            else:
                same_place = [
                    item for item in matches
                    if (current_workstream and item.workstream_id == current_workstream)
                    or (current_project and item.project_id == current_project)
                ]
                fitting = same_place or unscoped or matches
            if not fitting:
                raise ActionValidationError(f'The bucket "{asked}" belongs to a different board.')
            if len({(item.project_id, item.workstream_id) for item in fitting}) > 1:
                raise ActionValidationError(
                    f'More than one board has a bucket called "{asked}". Say which workstream or project.'
                )
            bucket = fitting[0]
            cleaned['bucket'] = bucket.name
            if bucket.workstream_id and bucket.workstream_id != current_workstream:
                cleaned['workstream_id'] = bucket.workstream_id
            elif bucket.project_id and bucket.project_id != current_project:
                cleaned['project_id'] = bucket.project_id

    # A task sits on one board: moving it to one takes it off the other.
    if cleaned.get('workstream_id') and current_project and not cleaned.get('project_id'):
        cleaned['project_id'] = None
    if cleaned.get('project_id') and current_workstream and not cleaned.get('workstream_id'):
        cleaned['workstream_id'] = None


def _action_payload(kind, arguments, registry):
    payload = dict(arguments)
    if kind in {'task.create', 'task.update'} and 'assignee_ref' in payload:
        payload['assignee_id'] = registry.user_id_for_ref(payload.pop('assignee_ref'))
    if 'supporter_refs' in payload:
        payload['supporter_ids'] = [registry.user_id_for_ref(ref) for ref in payload.pop('supporter_refs')]
    if 'assignee_refs' in payload:
        payload['assignee_ids'] = [registry.user_id_for_ref(ref) for ref in payload.pop('assignee_refs')]
    if kind in {'follow_up.create', 'follow_up.update'} and 'assignee_ref' in payload:
        payload['assigned_to'] = registry.user_id_for_ref(payload.pop('assignee_ref'))
    if kind == 'subtask.create' and 'assignee_ref' in payload:
        payload['assignee_id'] = registry.user_id_for_ref(payload.pop('assignee_ref'))
    for field, value in list(payload.items()):
        if isinstance(value, str):
            payload[field] = registry.expand(value)
        elif isinstance(value, list):
            payload[field] = [registry.expand(item) if isinstance(item, str) else item for item in value]
    # The project's name is also kept as text on the task; clear it with the link.
    if kind == 'task.update' and 'project_id' in payload and payload['project_id'] is None:
        payload['project'] = ''
    return payload


def action_group(action):
    """The heading a proposal sits under on the confirm card."""
    if action.kind in DELETE_KINDS:
        return 'Deletions'
    payload = action.payload
    if 'assignee_id' in payload or 'assignee_ids' in payload:
        ids = payload.get('assignee_ids') or [payload.get('assignee_id')]
        users = User.objects.filter(id__in=[value for value in ids if value])
        names = sorted(user.get_full_name() or user.email for user in users)
        return ', '.join(names) or 'Unassigned'
    return 'Other changes'


def _refuse_full_members(kind, payload, workspace_id):
    """Why this change cannot hand work to someone marked as full, or None.

    Someone already on a task may stay on it; only new work is refused.
    """
    if kind not in {'task.create', 'task.update', 'follow_up.create', 'follow_up.update', 'subtask.create'}:
        return None
    wanted = {payload.get('assignee_id'), payload.get('assigned_to'), *(payload.get('assignee_ids') or []), *(payload.get('supporter_ids') or [])} - {None}
    if kind == 'task.update':
        task = Task.objects.filter(id=payload.get('task_id'), workspace_id=workspace_id).first()
        if task:
            wanted -= {user.id for user in task.assignee_users()} | set(task.supporters.values_list('id', flat=True))
    full = Membership.objects.filter(workspace_id=workspace_id, user_id__in=wanted, no_capacity=True).select_related('user')
    names = ', '.join(sorted(item.user.get_full_name() or item.user.email for item in full))
    return f'{names} is marked as having no capacity, so Zuri did not give them more work.' if names else None


def _nothing_to_change(kind, payload):
    """Why a proposal would leave the workspace as it is, or None if it would not.

    A model that thinks an applied change failed proposes it again; a card that
    renames something to its own name only deepens the confusion.
    """
    if kind in {'workstream.update', 'bucket.update'}:
        model, id_field = (LookupValue, 'workstream_id') if kind == 'workstream.update' else (PlanBucket, 'bucket_id')
        item = model.objects.filter(id=payload.get(id_field)).only('name').first()
        if item and item.name == payload.get('name'):
            return f'It is already named "{item.name}".'
        return None
    if kind != 'task.update':
        return None
    task = Task.objects.filter(id=payload.get('task_id')).first()
    if task is None:
        return None
    stored = {'project_id': 'project_ref_id', 'workstream_id': 'workstream_ref_id'}
    for field, value in payload.items():
        if field in {'task_id', 'project'}:
            continue
        if field in {'assignee_id', 'assignee_ids'}:
            current = [user.id for user in task.assignee_users()]
            wanted = value if field == 'assignee_ids' else ([value] if value else [])
            if current != wanted:
                return None
            continue
        if field == 'supporter_ids':
            if sorted(task.supporters.values_list('id', flat=True)) != sorted(value):
                return None
            continue
        current = getattr(task, stored.get(field, field))
        if isinstance(current, date):
            current = current.isoformat()
        if (current or None) != (value if value != 0 else None):
            return None
    return 'Some tasks already match the requested change, so they were left out.'


def _described_change(field, value):
    """One field of a task change, in words the person confirming it can check."""
    if field == 'supporter_ids':
        users = User.objects.filter(id__in=value).order_by('first_name', 'id')
        return 'assistants: ' + (', '.join(user.get_full_name() or user.email for user in users) or 'none')
    if field == 'estimate_minutes':
        hours, minutes = divmod(value or 0, 60)
        return 'estimate: ' + ' '.join(part for part in (f'{hours}h' if hours else '', f'{minutes}m' if minutes else '') if part)
    if field == 'assignee_ids':
        users = {user.id: user for user in User.objects.filter(id__in=value)}
        return 'assignees: ' + ', '.join(users[item].get_full_name() or users[item].email for item in value if item in users)
    if field == 'assignee_id':
        user = User.objects.filter(id=value).first() if value else None
        return f'assignee: {(user.get_full_name() or user.email) if user else "no one"}'
    if field in {'workstream_id', 'project_id'}:
        model = LookupValue if field == 'workstream_id' else Project
        item = model.objects.filter(id=value).only('name').first() if value else None
        return f'{field[:-3]}: {item.name if item else "none"}'
    label = field.replace('_', ' ').replace(' percent', '')
    # Long text would crowd out the rest of the line.
    if field in {'description', 'blocker_details'}:
        return label
    if field == 'labels':
        return f'labels: {", ".join(value) or "none"}'
    if field == 'status':
        value = str(value).replace('_', ' ')
    if field == 'progress_percent':
        return f'{label}: {value}%'
    return f'{label}: {value if value not in (None, "") else "none"}'


def _change_summary(kind, payload, registry):
    if kind == 'bucket.reorder':
        names = dict(PlanBucket.objects.filter(id__in=payload['bucket_ids']).values_list('id', 'name'))
        return 'Reorder buckets: ' + ', '.join(names.get(item, 'Unknown') for item in payload['bucket_ids'])
    if kind == 'bucket.archive':
        item = PlanBucket.objects.filter(id=payload.get('bucket_id')).select_related('workstream', 'project').first()
        board = (item.workstream or item.project) if item else None
        return f'Archive bucket "{item.name if item else "Unknown"}"' + (f' on {board.name}' if board else '')
    if kind == 'workstream.archive':
        item = LookupValue.objects.filter(id=payload.get('workstream_id')).only('name').first()
        return f'Archive workstream "{item.name if item else "Unknown"}"'
    details = []
    if payload.get('assignee_id') or payload.get('assigned_to'):
        details.append(_described_change('assignee_id', payload.get('assignee_id') or payload.get('assigned_to')))
    for field in ('status', 'due_date'):
        if field in payload:
            details.append(_described_change(field, payload[field]))
    if 'completed' in payload or 'done' in payload:
        details.append('done' if payload.get('completed', payload.get('done')) else 'not done')
    if 'notes' in payload:
        details.append('notes')
    ending = f' ({", ".join(details)})' if details else ''
    if kind == 'subtask.create':
        task = Task.objects.filter(id=payload.get('task_id')).only('title').first()
        return f'Add subtask "{payload["title"][:120]}" to task "{registry.expand(task.title if task else "Unknown task")[:100]}"{ending}'
    if kind == 'subtask.update':
        item = TaskSubtask.objects.filter(id=payload.get('subtask_id')).only('title').first()
        renamed = f' renamed to "{payload["title"][:100]}"' if 'title' in payload else ''
        return f'Change subtask "{item.title[:100] if item else "Unknown"}"{renamed}{ending}'
    if kind == 'follow_up.update':
        item = FollowUp.objects.filter(id=payload.get('follow_up_id')).only('note').first()
        note = payload.get('note') or (item.note if item else 'Unknown')
        return f'Update follow-up "{note[:120]}"{ending}'
    if kind == 'planner.create':
        return f'Add "{payload["title"][:160]}" to your planner{ending}'
    item = PersonalTask.objects.filter(id=payload.get('item_id')).only('title').first()
    renamed = f' renamed to "{payload["title"][:100]}"' if 'title' in payload else ''
    return f'On your planner, change "{item.title[:120] if item else "Unknown"}"{renamed}{ending}'


def _addition_summary(kind, payload, registry):
    if kind in ARCHIVES_A_PLACE or kind in CHANGE_KINDS:
        return _change_summary(kind, payload, registry)
    if kind == 'workstream.create':
        return f'Create workstream "{payload["name"]}"'
    if kind == 'bucket.create':
        model, field = (LookupValue, 'workstream_id') if payload.get('workstream_id') else (Project, 'project_id')
        board = model.objects.filter(id=payload.get(field)).only('name').first()
        return f'Create bucket "{payload["name"]}" on {board.name if board else "its board"}'
    task = Task.objects.filter(id=payload.get('task_id')).only('title').first() if payload.get('task_id') else None
    title = registry.expand(task.title)[:100] if task else ''
    if kind == 'task.comment':
        return f'Comment on task "{title}": "{payload["body"][:140]}"'
    if kind == 'event.create':
        start, end = datetime.fromisoformat(payload['start_at']), datetime.fromisoformat(payload['end_at'])
        finish = f'{end:%H:%M}' if end.date() == start.date() else f'{end:%d %b %Y %H:%M}'
        return f'Add "{payload["title"][:120]}" to the calendar, {start:%d %b %Y %H:%M} to {finish}. Everyone is told about it.'
    details = []
    if payload.get('assigned_to'):
        details.append(_described_change('assignee_id', payload['assigned_to']))
    if payload.get('due_date'):
        details.append(f'due: {payload["due_date"]}')
    if title:
        details.append(f'task: {title}')
    return f'Create follow-up "{payload["note"][:140]}"' + (f' ({", ".join(details)})' if details else '')


def _action_summary(kind, payload, registry):
    if kind in SELF_CONTAINED_KINDS:
        return _addition_summary(kind, payload, registry)
    if kind == 'workstream.update':
        item = LookupValue.objects.filter(id=payload.get('workstream_id')).only('name').first()
        return f'Rename workstream "{item.name if item else "Unknown"}" to "{payload.get("name")}"'
    if kind == 'bucket.update':
        item = PlanBucket.objects.filter(id=payload.get('bucket_id')).select_related('workstream', 'project').first()
        board = (item.workstream or item.project) if item else None
        where = f' on {board.name}' if board else ''
        return f'Rename bucket "{item.name if item else "Unknown"}"{where} to "{payload.get("name")}"'
    if kind == 'task.archive':
        task = Task.objects.filter(id=payload.get('task_id')).only('title').first()
        title = registry.expand(task.title if task else 'Unknown task')[:140]
        return f'Archive task "{title}". It leaves the board and can be restored.'
    if kind == 'task.delete':
        task = Task.objects.filter(id=payload.get('task_id')).only('title').first()
        title = registry.expand(task.title if task else 'Unknown task')[:140]
        return f'Permanently delete task "{title}". Its comments, history and attachments are removed for good; the task itself can be put back for 24 hours.'
    if kind == 'memo.create':
        days = payload.get('banner_days', 7)
        banner = f' It shows as a banner for {days} day{"" if days == 1 else "s"}.' if days else ' It will not show as a banner.'
        noun = 'request memo' if payload.get('kind') == 'request' else 'memo'
        due = f' Answers needed by {payload["due_date"]}.' if payload.get('kind') == 'request' and payload.get('due_date') else ''
        return f'Post {noun} "{registry.expand(payload.get("title") or "Untitled memo")[:120]}" to everyone in the workspace.{due}{banner}'
    if kind == 'article.create':
        return f'Save "{registry.expand(payload.get("title") or "Untitled article")[:120]}" as an unpublished article draft. It will not be visible to the team until an owner or manager publishes it.'
    if kind == 'bucket.delete':
        item = PlanBucket.objects.filter(id=payload.get('bucket_id')).select_related('workstream', 'project').first()
        board = (item.workstream or item.project) if item else None
        target = PlanBucket.objects.filter(id=payload.get('move_to_bucket_id')).only('name').first() if payload.get('move_to_bucket_id') else None
        moved = f' Its tasks move to "{target.name}".' if target else ''
        return f'Permanently delete bucket "{item.name if item else "Unknown"}"{f" on {board.name}" if board else ""}.{moved} This cannot be undone.'
    if kind == 'project.delete':
        project = Project.objects.filter(id=payload.get('project_id')).only('name').first()
        name = registry.expand(project.name if project else 'Unknown project')[:120]
        count = Task.objects.filter(project_ref_id=payload.get('project_id')).count()
        return f'Permanently delete project "{name}" ({count} {"task" if count == 1 else "tasks"} in it). This cannot be undone.'
    if kind == 'task.create':
        detail = registry.expand(payload.get('title') or 'Untitled task')
        return f'Create task "{detail}"'
    if kind == 'task.update':
        task = Task.objects.filter(id=payload.get('task_id')).only('title').first()
        # Who and where lead, so they survive when a long line is cut.
        order = ['assignee_id', 'assignee_ids', 'supporter_ids', 'bucket', 'workstream_id', 'project_id', 'status', 'due_date', 'estimate_minutes']
        fields = sorted(
            (field for field in payload if field not in {'task_id', 'project'}),
            key=lambda field: (order.index(field) if field in order else len(order), field),
        )
        changes = ', '.join(_described_change(field, payload[field]) for field in fields)
        title = registry.expand(task.title if task else 'Unknown task')[:120]
        return f'Update task "{title}" ({changes})'
    if kind == 'project.create':
        return f'Create project "{registry.expand(payload.get("name") or "Untitled project")}"'
    project = Project.objects.filter(id=payload.get('project_id')).only('name').first()
    fields = sorted(field for field in payload if field != 'project_id')
    labels = ', '.join(field.replace('_', ' ') for field in fields)
    return f'Update project "{registry.expand(project.name if project else "Unknown project")}" ({labels})'


def task_leaving_its_place(proposal):
    """The task id a proposal takes off its bucket or board, or None."""
    payload = proposal.payload
    moved = proposal.kind == 'task.update' and (
        {'bucket', 'workstream_id', 'project_id'} & set(payload) or payload.get('status') in {'done', 'cancelled'}
    )
    return payload.get('task_id') if moved or proposal.kind in {'task.archive', 'task.delete'} else None


def create_action_proposal(action, registry, workspace_id, actor, planned_buckets=(), zone=None, leaving=()):
    action = _normalize_action(action)
    kind, arguments = _validate_action(action, registry, workspace_id, actor, planned_buckets, leaving)
    payload = _action_payload(kind, arguments, registry)
    if kind == 'event.create':
        # Kept with its offset, so the time means what the reader meant by it.
        zone = zone or local_zone(None)
        for field in ('start_at', 'end_at'):
            moment = datetime.fromisoformat(payload[field])
            payload[field] = (moment if moment.tzinfo else moment.replace(tzinfo=zone)).isoformat()
    refusal = _nothing_to_change(kind, payload) or _refuse_full_members(kind, payload, workspace_id)
    if refusal:
        raise ActionValidationError(refusal)
    proposal = AiAction.objects.create(
        workspace_id=workspace_id,
        requested_by=actor,
        kind=kind,
        payload=payload,
        summary=_action_summary(kind, payload, registry)[:SUMMARY_MAX_CHARS],
        expires_at=timezone.now() + ACTION_TTL,
    )
    return proposal


def _call_view(view, request, **kwargs):
    try:
        response = view(request, **kwargs)
    except Exception as exc:
        raise ActionExecutionError(str(exc), getattr(exc, 'status_code', 500)) from exc
    body = json.loads(response.content.decode() or '{}')
    if response.status_code >= 400:
        raise ActionExecutionError(body.get('error') or 'The workspace action could not be completed.', response.status_code)
    return body


UNDO_WINDOW = timedelta(hours=24)


def _task_restore_fields(task):
    """The fields needed to recreate a task that is about to be permanently deleted."""
    return {
        'title': task.title,
        'description': task.description,
        'status': task.status,
        'priority': task.priority,
        'due_date': task.due_date.isoformat() if task.due_date else None,
        'start_date': task.start_date.isoformat() if task.start_date else None,
        'progress_percent': task.progress_percent,
        'labels': list(task.labels or []),
        'bucket': task.bucket,
        'project_id': task.project_ref_id,
        'workstream_id': task.workstream_ref_id,
        'assignee_id': task.assignee_id,
    }


def _fields_to_remember(payload):
    """Every task field a change can move, so putting it back leaves nothing behind."""
    fields = set(payload) - {'task_id'}
    if fields & {'assignee_id', 'assignee_ids'}:
        fields = (fields - {'assignee_id', 'assignee_ids'}) | {'assignee_ids'}
    if fields & {'bucket', 'project', 'project_id', 'workstream_id'}:
        fields |= {'bucket', 'project', 'project_id', 'workstream_id'}
    if fields & {'status', 'progress_percent'}:
        fields |= {'status', 'progress_percent', 'actual_completion_date', 'blocker_details'}
    return sorted(fields)


def _task_values(task_id, fields):
    task = Task.objects.get(id=task_id)
    columns = {'project_id': 'project_ref_id', 'workstream_id': 'workstream_ref_id'}
    values = {}
    for field in fields:
        if field == 'assignee_ids':
            values[field] = [user.id for user in task.assignee_users()]
            continue
        if field == 'supporter_ids':
            values[field] = sorted(task.supporters.values_list('id', flat=True))
            continue
        value = getattr(task, columns.get(field, field))
        values[field] = value.isoformat() if isinstance(value, date) else value
    return values


def _current_values(action, before):
    """What the thing an edit changed looks like now, in the shape it was remembered."""
    if action.kind == 'task.update':
        return _task_values(action.payload.get('task_id'), sorted(before))
    if action.kind == 'task.archive':
        return {'state': Task.objects.get(id=action.payload.get('task_id')).state}
    if action.kind == 'workstream.update':
        return {'name': LookupValue.objects.get(id=action.payload.get('workstream_id')).name}
    if action.kind == 'workstream.archive':
        return {'is_active': LookupValue.objects.get(id=action.payload.get('workstream_id')).is_active}
    if action.kind == 'bucket.archive':
        return {'is_active': PlanBucket.objects.get(id=action.payload.get('bucket_id')).is_active}
    if action.kind == 'bucket.reorder':
        ids = before.get('order') or []
        return {'order': list(PlanBucket.objects.filter(id__in=ids).order_by('position', 'id').values_list('id', flat=True))}
    return {'name': PlanBucket.objects.get(id=action.payload.get('bucket_id')).name}


def _change_in_place(action, actor, changes):
    """PATCH the record an edit is about, through the same endpoint the app uses."""
    if action.kind == 'bucket.reorder':
        scope = PlanBucket.objects.filter(id=changes['order'][0]).values('project_id', 'workstream_id').first() or {}
        body = {'bucket_ids': changes['order'], **{key: value for key, value in scope.items() if value}}
        return _patch(plan_bucket_reorder, actor, body, workspace_id=action.workspace_id)
    request = RequestFactory().patch('/api/zuri-change/', data=json.dumps(changes), content_type='application/json')
    request.user = actor
    if action.kind in {'task.update', 'task.archive'}:
        return _call_view(task_detail, request, task_id=action.payload.get('task_id'))
    if action.kind in {'workstream.update', 'workstream.archive'}:
        return _call_view(lookup_value_detail, request, workspace_id=action.workspace_id, value_id=action.payload.get('workstream_id'))
    return _call_view(plan_bucket_detail, request, workspace_id=action.workspace_id, bucket_id=action.payload.get('bucket_id'))


def undo_action(action, actor):
    """Put back what a confirmed Zuri change did, within a day of it.

    A deleted task is created again. An edit is reversed only while the record
    still looks the way the edit left it, so undo never overwrites later work.
    """
    result = action.result or {}
    remembered = result.get('undo')
    deleted = result.get('restore') if action.kind == 'task.delete' else None
    if action.status != 'executed' or not (isinstance(deleted, dict) or isinstance(remembered, dict)):
        raise ActionExecutionError('That action cannot be undone.', 409)
    if result.get('restored_task') or result.get('undone'):
        raise ActionExecutionError('That was already undone.', 409)
    if deleted and not Membership.objects.filter(workspace_id=action.workspace_id, user=actor, role='owner').exists():
        raise ActionExecutionError(DELETE_OWNER_ONLY_MESSAGE, 403)
    if action.resolved_at and timezone.now() - action.resolved_at > UNDO_WINDOW:
        raise ActionExecutionError('It is too late to undo that change.', 409)
    if not deleted:
        try:
            current = _current_values(action, remembered['before'])
        except (Task.DoesNotExist, LookupValue.DoesNotExist, PlanBucket.DoesNotExist):
            raise ActionExecutionError('What that changed no longer exists.', 404)
        if current != remembered['after']:
            raise ActionExecutionError('This was changed again after that edit, so it was not undone.', 409)
        _change_in_place(action, actor, remembered['before'])
        return {**result, 'undone': True}
    restore = deleted
    payload = {key: value for key, value in restore.items() if value not in (None, '')}
    request = RequestFactory().post('/api/tasks/', data=json.dumps(payload), content_type='application/json')
    request.user = actor
    created = _call_view(task_list, request, workspace_id=action.workspace_id)
    return {**(action.result or {}), 'restored_task': (created.get('task') or {}).get('id') or True}


def _post(view, actor, payload, **kwargs):
    request = RequestFactory().post('/api/zuri-change/', data=json.dumps(payload), content_type='application/json')
    request.user = actor
    return _call_view(view, request, **kwargs)


def _patch(view, actor, payload, **kwargs):
    request = RequestFactory().patch('/api/zuri-change/', data=json.dumps(payload), content_type='application/json')
    request.user = actor
    return _call_view(view, request, **kwargs)


def execute_action(action, actor):
    factory = RequestFactory()
    payload = action.payload
    # Checked again: someone may have been marked full since the proposal.
    full = _refuse_full_members(action.kind, payload, action.workspace_id)
    if full:
        raise ActionExecutionError(full, 409)
    if action.kind in ARCHIVES_A_PLACE:
        if action.kind == 'bucket.archive':
            bucket = PlanBucket.objects.filter(id=payload.get('bucket_id'), workspace_id=action.workspace_id).first()
            busy = _open_tasks_in(action.workspace_id, bucket=bucket) if bucket else 0
        else:
            busy = _open_tasks_in(action.workspace_id, workstream_id=payload.get('workstream_id'))
        if busy:
            raise ActionExecutionError('There are open tasks there again. Move or finish them first.', 409)
        result = _change_in_place(action, actor, {'is_active': False})
        return {**result, 'undo': {'before': {'is_active': True}, 'after': {'is_active': False}}}
    if action.kind == 'bucket.reorder':
        wanted = payload['bucket_ids']
        first = PlanBucket.objects.filter(id=wanted[0], workspace_id=action.workspace_id, is_active=True).first()
        if first is None:
            raise ActionExecutionError('Bucket was not found in this workspace.', 404)
        scope = {'project_id': first.project_id, 'workstream_id': first.workstream_id}
        current = list(PlanBucket.objects.filter(workspace_id=action.workspace_id, is_active=True, **scope).order_by('position', 'id').values_list('id', flat=True))
        # The endpoint wants every bucket on the board; any not named keep their order after.
        order = [item for item in wanted if item in current] + [item for item in current if item not in wanted]
        result = _patch(plan_bucket_reorder, actor, {'bucket_ids': order, **{key: value for key, value in scope.items() if value}}, workspace_id=action.workspace_id)
        return {**result, 'undo': {'before': {'order': current}, 'after': {'order': order}}}
    if action.kind == 'subtask.create':
        if not _seen_tasks(action.workspace_id, actor).filter(id=payload.get('task_id')).exists():
            raise ActionExecutionError('Task was not found in this workspace.', 404)
        body = {key: value for key, value in payload.items() if key != 'task_id'}
        return _post(task_subtask_list, actor, body, task_id=payload.get('task_id'))
    if action.kind == 'subtask.update':
        body = {key: value for key, value in payload.items() if key != 'subtask_id'}
        return _patch(task_subtask_detail, actor, body, subtask_id=payload.get('subtask_id'))
    if action.kind == 'follow_up.update':
        body = {key: value for key, value in payload.items() if key != 'follow_up_id'}
        return _patch(follow_up_detail, actor, body, follow_up_id=payload.get('follow_up_id'))
    if action.kind == 'planner.create':
        body = {key: value for key, value in payload.items() if value is not None}
        return _post(personal_task_list, actor, body, workspace_id=action.workspace_id)
    if action.kind == 'planner.update':
        body = {('is_done' if key == 'done' else key): value for key, value in payload.items() if key != 'item_id'}
        return _patch(personal_task_detail, actor, body, workspace_id=action.workspace_id, task_id=payload.get('item_id'))
    if action.kind == 'workstream.create':
        return _post(lookup_value_list, actor, {'kind': 'workstream', 'name': payload['name']}, workspace_id=action.workspace_id)
    if action.kind == 'bucket.create':
        return _post(plan_bucket_list, actor, payload, workspace_id=action.workspace_id)
    if action.kind == 'task.comment':
        task_id = payload.get('task_id')
        if not _seen_tasks(action.workspace_id, actor).filter(id=task_id).exists():
            raise ActionExecutionError('Task was not found in this workspace.', 404)
        return _post(task_comment_list, actor, {'body': payload['body']}, task_id=task_id)
    if action.kind == 'event.create':
        return _post(calendar_event_list, actor, payload, workspace_id=action.workspace_id)
    if action.kind == 'follow_up.create':
        return _post(follow_up_list, actor, payload, workspace_id=action.workspace_id)
    if action.kind in {'task.create', 'task.update'} and payload.get('bucket') not in (None, 'Backlog'):
        # The task endpoint would quietly make up a missing bucket, which happens
        # when the proposal that creates it was left unticked.
        if not PlanBucket.objects.filter(workspace_id=action.workspace_id, name=payload['bucket'], is_active=True).exists():
            raise ActionExecutionError(f'There is no bucket called "{payload["bucket"]}" yet. Confirm the new bucket first.', 409)
    if action.kind == 'task.archive':
        task_id = action.payload.get('task_id')
        request = factory.delete(f'/api/tasks/{task_id}/')
        request.user = actor
        previous = Task.objects.filter(id=task_id).values_list('state', flat=True).first()
        result = _call_view(task_detail, request, task_id=task_id)
        return {**result, 'undo': {'before': {'state': previous}, 'after': {'state': 'archived'}}}
    if action.kind in DELETE_KINDS:
        # Checked again here, not just when the proposal was made: the role can
        # change while a proposal stays open.
        if not Membership.objects.filter(workspace_id=action.workspace_id, user=actor, role='owner').exists():
            raise ActionExecutionError(DELETE_OWNER_ONLY_MESSAGE, 403)
        if action.kind == 'task.delete':
            task_id = action.payload.get('task_id')
            if not Task.objects.filter(id=task_id, workspace_id=action.workspace_id).exists():
                raise ActionExecutionError('Task was not found in this workspace.', 404)
            task = Task.objects.filter(id=task_id, workspace_id=action.workspace_id).first()
            restore = _task_restore_fields(task)
            request = factory.delete(f'/api/tasks/{task_id}/?permanent=1')
            request.user = actor
            result = _call_view(task_detail, request, task_id=task_id)
            # Kept so an undo can put the task back. Comments, history and
            # attachments go with the task and are not part of what comes back.
            return {**result, 'restore': restore}
        if action.kind == 'bucket.delete':
            bucket = PlanBucket.objects.filter(id=payload.get('bucket_id'), workspace_id=action.workspace_id).first()
            if bucket is None:
                raise ActionExecutionError('Bucket was not found in this workspace.', 404)
            target = payload.get('move_to_bucket_id')
            if not target and _tasks_in(action.workspace_id, bucket=bucket).exists():
                raise ActionExecutionError('That bucket holds tasks again. Move them first.', 409)
            query = f'?permanent=1&destination_bucket_id={target}' if target else '?permanent=1'
            request = factory.delete(f'/api/zuri-change/{query}')
            request.user = actor
            return _call_view(plan_bucket_detail, request, workspace_id=action.workspace_id, bucket_id=bucket.id)
        project_id = action.payload.get('project_id')
        request = factory.delete(f'/api/workspaces/{action.workspace_id}/projects/{project_id}/')
        request.user = actor
        return _call_view(project_detail, request, workspace_id=action.workspace_id, project_id=project_id)
    if action.kind in {'workstream.update', 'bucket.update'}:
        model, id_field = (LookupValue, 'workstream_id') if action.kind == 'workstream.update' else (PlanBucket, 'bucket_id')
        previous = model.objects.filter(id=action.payload.get(id_field), workspace_id=action.workspace_id).values_list('name', flat=True).first()
        result = _change_in_place(action, actor, {'name': action.payload.get('name')})
        return {**result, 'undo': {'before': {'name': previous}, 'after': {'name': action.payload.get('name')}}}
    if action.kind == 'memo.create':
        request = factory.post(f'/api/workspaces/{action.workspace_id}/memos/', data=json.dumps(action.payload), content_type='application/json')
        request.user = actor
        return _call_view(memo_list, request, workspace_id=action.workspace_id)
    if action.kind == 'article.create':
        request = factory.post(
            f'/api/workspaces/{action.workspace_id}/articles/',
            data=json.dumps({**action.payload, 'status': 'draft'}),
            content_type='application/json',
        )
        request.user = actor
        return _call_view(article_list, request, workspace_id=action.workspace_id)
    if action.kind == 'task.create':
        request = factory.post('/api/tasks/', data=json.dumps(action.payload), content_type='application/json')
        request.user = actor
        return _call_view(task_list, request, workspace_id=action.workspace_id)
    if action.kind == 'task.update':
        task_id = action.payload.get('task_id')
        payload = {key: value for key, value in action.payload.items() if key != 'task_id'}
        request = factory.patch(f'/api/tasks/{task_id}/', data=json.dumps(payload), content_type='application/json')
        request.user = actor
        fields = _fields_to_remember(action.payload)
        task = Task.objects.filter(id=task_id, workspace_id=action.workspace_id).first()
        before = _task_values(task_id, fields) if task else None
        result = _call_view(task_detail, request, task_id=task_id)
        return {**result, 'undo': {'before': before, 'after': _task_values(task_id, fields)}}
    if action.kind == 'project.create':
        request = factory.post('/api/projects/', data=json.dumps(action.payload), content_type='application/json')
        request.user = actor
        return _call_view(project_list, request, workspace_id=action.workspace_id)
    project_id = action.payload.get('project_id')
    payload = {key: value for key, value in action.payload.items() if key != 'project_id'}
    request = factory.patch(f'/api/projects/{project_id}/', data=json.dumps(payload), content_type='application/json')
    request.user = actor
    return _call_view(project_detail, request, workspace_id=action.workspace_id, project_id=project_id)
