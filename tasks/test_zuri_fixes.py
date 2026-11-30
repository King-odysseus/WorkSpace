"""Zuri's privacy filter, saved chats, renames and feedback on earlier proposals."""

import io
import json
from datetime import timedelta, timezone as datetime_timezone
from unittest import mock
from urllib.error import HTTPError

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from .ai_actions import PrivacyBoundaryError, PrivacyRegistry, build_workspace_snapshot
from .ai_context import task_budget
from .ai_stream import partial_answer, visible_reply
from .models import AiAction, AiUsage, CalendarEvent, FollowUp, LookupValue, Membership, PersonalPlanner, PersonalTask, PlanBucket, Project, Task, TaskComment, TaskSubtask, Workspace, WorkspaceNotification
from .web_search import SearchError
from .workspace_tools import _setting


class _ZuriCase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='fix-owner@example.com', email='fix-owner@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Fix Workspace', slug='fix-workspace')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        setting = _setting(self.workspace.id)
        setting.ai_enabled = True
        setting.ai_default_provider = 'openai'
        setting.ai_enabled_providers = ['openai']
        setting.save()
        self.client.force_login(self.owner)

    def chat(self, payload, answer='ok', then=()):
        """Post to Zuri; the provider gives `answer`, then each of `then` in turn."""
        captured = {}
        answers = [answer, *then]

        class _Response:
            def read(self):
                content = answers[min(captured['calls'], len(answers)) - 1]
                usage = {'prompt_tokens': 10, 'completion_tokens': 5}
                return json.dumps({'choices': [{'message': {'content': content}}], 'usage': usage}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            captured['body'] = json.loads(request.data.decode())
            captured['calls'] = captured.get('calls', 0) + 1
            return _Response()

        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', fake_urlopen):
            with mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test-key'}):
                response = self.client.post(
                    reverse('workspace-ai-chat', args=[self.workspace.id]),
                    data=json.dumps(payload), content_type='application/json',
                )
        self.calls = captured.get('calls', 0)
        return response, captured.get('body')

    def propose(self, *actions):
        response, _ = self.chat({'message': 'Please do it.'}, answer=json.dumps({'answer': 'Prepared.', 'actions': list(actions)}))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def confirm(self, action_id):
        return self.client.post(
            reverse('workspace-ai-action', args=[self.workspace.id, action_id]),
            data=json.dumps({'decision': 'confirm'}), content_type='application/json',
        )

    def snapshot(self, body):
        return json.loads(body['messages'][0]['content'].split('Workspace snapshot: ', 1)[1])


class ZuriPrivacyFilterTests(_ZuriCase):
    def registry(self):
        return PrivacyRegistry(self.workspace.id, self.owner)

    def test_ordinary_sentences_with_numbers_are_not_addresses_or_cards(self):
        for sentence in (
            'Re-proposing the same 55 blind would likely fail the same way.',
            'I can send 50 now and the rest the same way.',
            'Review 3 proposals on the road to launch.',
            'Draft 2 posts about road safety.',
            'Move them from 2026-11-30 2026-12-01 to next week.',
            'We have 6 weeks to drive sign-ups.',
        ):
            self.assertEqual(self.registry().protect(sentence), sentence)

    def test_real_addresses_and_cards_are_still_blocked(self):
        for detail in (
            '12 Baker Street', '12 baker street', '221B Baker St', '1600 Pennsylvania Avenue',
            '10 Downing Street, London', '45 Martin Luther King Boulevard', '4 Elm Drive',
            '4111 1111 1111 1111', '4111111111111111', '3782 822463 10005',
        ):
            with self.assertRaises(PrivacyBoundaryError, msg=detail):
                self.registry().protect(f'Send it to {detail} today.')

    def test_the_refusal_names_what_it_matched(self):
        with self.assertRaisesMessage(PrivacyBoundaryError, '"12 Baker Street" looks like a street address'):
            self.registry().protect('Deliver to 12 Baker Street.')

    def test_an_earlier_turn_with_personal_data_is_masked_instead_of_blocking(self):
        response, body = self.chat({
            'message': 'try again',
            'history': [
                {'role': 'user', 'content': 'Call them on 0712345678 about 12 Baker Street.'},
                {'role': 'assistant', 'content': 'Noted.'},
            ],
        })
        self.assertEqual(response.status_code, 200)
        sent = json.dumps(body['messages'][1:])
        self.assertNotIn('0712345678', sent)
        self.assertNotIn('Baker', sent)
        self.assertIn('[PHONE_1]', sent)

    def test_a_task_title_with_a_phone_number_does_not_block_the_workspace(self):
        Task.objects.create(workspace=self.workspace, title='Call 0712345678')
        response, body = self.chat({'message': 'What is on the board?'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.snapshot(body)['tasks'][0]['title'], 'Call [PHONE_1]')

    def test_a_hidden_detail_cannot_be_written_back_over_the_real_one(self):
        task = Task.objects.create(workspace=self.workspace, title='Call 0712345678')
        result = self.propose({'kind': 'task.update', 'arguments': {'task_id': task.id, 'title': 'Call [PHONE_1] today'}})
        self.assertEqual(result['pending_actions'], [])
        self.assertIn('hidden personal detail', result['action_error'])


class ZuriEditActionTests(_ZuriCase):
    def setUp(self):
        super().setUp()
        self.daily = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='New Strategy', slug='new-strategy')
        self.bucket = PlanBucket.objects.create(workspace=self.workspace, workstream=self.daily, name='Publicity')

    def test_a_workstream_is_renamed_after_confirming(self):
        task = Task.objects.create(workspace=self.workspace, title='Plan', workstream_ref=self.daily, workstream='New Strategy', bucket='Publicity')
        result = self.propose({'kind': 'workstream.update', 'arguments': {'workstream_id': self.daily.id, 'name': 'Daily Operations'}})
        [proposal] = result['pending_actions']
        self.assertEqual(proposal['summary'], 'Rename workstream "New Strategy" to "Daily Operations"')
        self.assertEqual(self.confirm(proposal['id']).status_code, 200)
        self.daily.refresh_from_db()
        task.refresh_from_db()
        self.assertEqual(self.daily.name, 'Daily Operations')
        self.assertEqual(task.workstream, 'Daily Operations')

    def test_a_bucket_is_renamed_and_its_tasks_follow(self):
        task = Task.objects.create(workspace=self.workspace, title='Post', workstream_ref=self.daily, bucket='Publicity')
        result = self.propose({'kind': 'bucket.update', 'arguments': {'bucket_id': self.bucket.id, 'name': 'Marketing'}})
        [proposal] = result['pending_actions']
        self.assertEqual(proposal['summary'], 'Rename bucket "Publicity" on New Strategy to "Marketing"')
        self.assertEqual(self.confirm(proposal['id']).status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.bucket, 'Marketing')

    def test_a_manager_without_the_permission_cannot_rename_a_workstream(self):
        manager = User.objects.create_user(username='fix-manager@example.com', email='fix-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager', permissions=['use_ai'])
        self.client.force_login(manager)
        result = self.propose({'kind': 'workstream.update', 'arguments': {'workstream_id': self.daily.id, 'name': 'Mine'}})
        self.assertEqual(result['pending_actions'], [])
        self.assertIn('permission', result['action_error'])

    def test_the_snapshot_gives_each_bucket_an_id(self):
        _, body = self.chat({'message': 'List the buckets.'})
        self.assertIn({'id': self.bucket.id, 'name': 'Publicity', 'project_id': None, 'workstream_id': self.daily.id}, self.snapshot(body)['buckets'])

    def test_a_misspelled_bucket_is_refused_rather_than_created(self):
        task = Task.objects.create(workspace=self.workspace, title='Post', bucket='Backlog')
        result = self.propose({'kind': 'task.update', 'arguments': {'task_id': task.id, 'bucket': 'Publicty'}})
        self.assertEqual(result['pending_actions'], [])
        self.assertIn('There is no bucket called "Publicty"', result['action_error'])
        self.assertFalse(PlanBucket.objects.filter(name='Publicty').exists())

    def test_moving_a_project_task_into_a_workstream_bucket_moves_its_board_too(self):
        project = Project.objects.create(workspace=self.workspace, name='Website')
        task = Task.objects.create(workspace=self.workspace, title='Post', project_ref=project, project='Website', bucket='Backlog')
        result = self.propose({'kind': 'task.update', 'arguments': {'task_id': task.id, 'bucket': 'publicity'}})
        [proposal] = result['pending_actions']
        self.assertIn('bucket: Publicity, workstream: New Strategy, project: none', proposal['summary'])
        self.assertEqual(self.confirm(proposal['id']).status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.bucket, 'Publicity')
        self.assertEqual(task.workstream_ref_id, self.daily.id)
        self.assertIsNone(task.project_ref_id)
        self.assertEqual(task.project, '')

    def test_a_bucket_name_shared_by_two_boards_has_to_be_qualified(self):
        other = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Support', slug='support')
        PlanBucket.objects.create(workspace=self.workspace, workstream=other, name='Publicity')
        result = self.propose({'kind': 'task.create', 'arguments': {'title': 'Post', 'bucket': 'Publicity'}})
        self.assertEqual(result['pending_actions'], [])
        self.assertIn('More than one board', result['action_error'])

    def test_a_proposal_waits_a_day_and_a_long_summary_is_cut_to_fit(self):
        task = Task.objects.create(workspace=self.workspace, title='T' * 200, bucket='Backlog')
        result = self.propose({'kind': 'task.update', 'arguments': {
            'task_id': task.id, 'bucket': 'Publicity', 'status': 'todo', 'priority': 'high',
            'due_date': '2026-12-01', 'start_date': '2026-11-30', 'progress_percent': 5,
            'description': 'd', 'labels': ['a'], 'assignee_ref': 'me', 'blocker_details': 'b',
        }})
        action = AiAction.objects.get(id=result['pending_actions'][0]['id'])
        self.assertLessEqual(len(action.summary), 300)
        self.assertGreater(action.expires_at, timezone.now() + timedelta(hours=23))

    def test_zuri_is_told_what_became_of_its_earlier_proposals(self):
        base = {'workspace': self.workspace, 'requested_by': self.owner, 'kind': 'task.create', 'payload': {}}
        later = timezone.now() + timedelta(hours=1)
        AiAction.objects.create(**base, summary='Create task "Done one"', status='executed', expires_at=later)
        AiAction.objects.create(**base, summary='Create task "Broken one"', status='failed', error='Bucket was not found.', expires_at=later)
        AiAction.objects.create(**base, summary='Create task "Waiting one"', status='pending', expires_at=later)
        AiAction.objects.create(**base, summary='Create task "Old one"', status='pending', expires_at=timezone.now() - timedelta(minutes=1))
        _, body = self.chat({'message': 'What happened?'})
        rows = {row['change']: row for row in self.snapshot(body)['recent_proposals']}
        self.assertEqual(rows['Create task "Done one"']['status'], 'applied')
        self.assertEqual(rows['Create task "Broken one"']['reason'], 'Bucket was not found.')
        self.assertEqual(rows['Create task "Waiting one"']['status'], 'not_confirmed_yet')
        self.assertEqual(rows['Create task "Old one"']['status'], 'expired')


class ZuriSavedChatTests(_ZuriCase):
    def send(self, method, payload):
        url = reverse('workspace-ai-library', args=[self.workspace.id])
        return getattr(self.client, method)(url, data=json.dumps(payload), content_type='application/json')

    def saved(self):
        return self.client.get(reverse('workspace-ai-library', args=[self.workspace.id])).json()

    def entry(self, chat_id, updated, text='Hi', turns=1):
        return {'id': chat_id, 'title': text, 'folder': '', 'updatedAt': updated, 'turns': [{'role': 'user', 'content': text}] * turns}

    def test_saving_one_chat_leaves_the_others_in_place(self):
        self.send('patch', {'upsert': [self.entry('a', '2026-11-01')]})
        self.send('patch', {'upsert': [self.entry('b', '2026-11-02')]})
        self.assertEqual([chat['id'] for chat in self.saved()['chats']], ['b', 'a'])
        self.assertEqual(self.saved()['owner'], self.owner.id)

    def test_an_older_copy_cannot_overwrite_a_newer_one(self):
        self.send('patch', {'upsert': [self.entry('a', '2026-11-02', 'new')]})
        self.send('patch', {'upsert': [self.entry('a', '2026-11-01', 'old')]})
        self.assertEqual(self.saved()['chats'][0]['title'], 'new')

    def test_a_chat_is_removed_only_when_asked(self):
        self.send('patch', {'upsert': [self.entry('a', '2026-11-01'), self.entry('b', '2026-11-02')]})
        self.send('patch', {'remove': ['a']})
        self.assertEqual([chat['id'] for chat in self.saved()['chats']], ['b'])

    def test_a_browser_on_the_old_version_cannot_erase_newer_chats(self):
        self.send('patch', {'upsert': [self.entry('a', '2026-11-01')]})
        self.send('put', {'chats': [self.entry('b', '2026-10-01')], 'folders': []})
        self.assertEqual({chat['id'] for chat in self.saved()['chats']}, {'a', 'b'})

    def test_long_chats_keep_far_more_than_twenty_messages(self):
        self.send('patch', {'upsert': [self.entry('a', '2026-11-01', turns=150)]})
        self.assertEqual(len(self.saved()['chats'][0]['turns']), 150)

    def test_folders_survive_a_save_that_does_not_mention_them(self):
        self.send('patch', {'folders': ['Ops'], 'upsert': [{**self.entry('a', '2026-11-01'), 'folder': 'Ops'}]})
        self.send('patch', {'upsert': [self.entry('b', '2026-11-02')]})
        self.assertEqual(self.saved()['folders'], ['Ops'])
        self.assertEqual({chat['folder'] for chat in self.saved()['chats']}, {'Ops', ''})


class ZuriConfirmButtonTests(_ZuriCase):
    PROSE = json.dumps({'answer': 'Proposed: add the task. Press **Confirm** on it.', 'actions': None})
    ATTACHED = json.dumps({'answer': 'Press Confirm.', 'actions': [{'kind': 'task.create', 'arguments': {'title': 'Review'}}]})

    def test_a_reply_that_forgets_its_actions_is_asked_for_them(self):
        response, body = self.chat({'message': 'Send the batch.'}, answer=self.PROSE, then=[self.ATTACHED])
        self.assertEqual(self.calls, 2)
        self.assertEqual([item['summary'] for item in response.json()['pending_actions']], ['Create task "Review"'])
        self.assertEqual(response.json()['answer'], 'Press Confirm.')
        self.assertEqual([turn['role'] for turn in body['messages'][-3:]], ['user', 'assistant', 'user'])
        usage = AiUsage.objects.get(workspace=self.workspace, user=self.owner)
        self.assertEqual((usage.messages, usage.prompt_tokens, usage.completion_tokens), (1, 20, 10))

    def test_the_reader_is_told_when_no_changes_ever_arrive(self):
        response, _ = self.chat({'message': 'Send the batch.'}, answer=self.PROSE)
        self.assertEqual(self.calls, 2)
        self.assertEqual(response.json()['pending_actions'], [])
        self.assertIn('Proposed: add the task.', response.json()['answer'])
        self.assertIn('no changes were attached', response.json()['answer'])

    def test_an_ordinary_answer_is_not_asked_twice(self):
        response, _ = self.chat({'message': 'How many tasks?'}, answer='You have none. Can you confirm which board you mean?')
        self.assertEqual(self.calls, 1)
        self.assertNotIn('no changes were attached', response.json()['answer'])

    def test_rejected_changes_are_explained_in_the_reply(self):
        actions = [{'kind': 'task.create', 'arguments': {'title': name, 'bucket': 'Nowhere'}} for name in ('A', 'B')]
        result = self.propose(*actions)
        self.assertIn('Not prepared, so not on the Confirm card:', result['answer'])
        self.assertIn('There is no bucket called "Nowhere"', result['answer'])
        self.assertIn('(2 changes)', result['answer'])


class ZuriVisibleResultTests(_ZuriCase):
    def setUp(self):
        super().setUp()
        self.owner.first_name, self.owner.last_name = 'Greg', 'Stone'
        self.owner.save()
        self.board = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='November', slug='november')
        self.bucket = PlanBucket.objects.create(workspace=self.workspace, workstream=self.board, name='General')
        self.task = Task.objects.create(workspace=self.workspace, title='Review', workstream_ref=self.board, workstream='November', bucket='General')

    def domains(self):
        return self.client.get(reverse('workspace-pulse', args=[self.workspace.id])).json()['domains']

    def apply(self, action):
        [proposal] = self.propose(action)['pending_actions']
        self.assertEqual(self.confirm(proposal['id']).status_code, 200)

    def test_the_confirm_card_names_who_gets_the_task(self):
        [proposal] = self.propose({'kind': 'task.update', 'arguments': {'task_id': self.task.id, 'assignee_ref': 'me', 'progress_percent': 20}})['pending_actions']
        self.assertEqual(proposal['summary'], 'Update task "Review" (assignee: Greg Stone, progress: 20%)')

    def test_a_change_already_made_is_not_proposed_again(self):
        assign = {'kind': 'task.update', 'arguments': {'task_id': self.task.id, 'assignee_ref': 'me'}}
        self.apply(assign)
        for action in (assign, {'kind': 'workstream.update', 'arguments': {'workstream_id': self.board.id, 'name': 'November'}}):
            result = self.propose(action)
            self.assertEqual(result['pending_actions'], [], action)
            self.assertIn('already', result['action_error'])

    def test_a_renamed_workstream_is_noticed_by_open_windows(self):
        before = self.domains()
        self.apply({'kind': 'workstream.update', 'arguments': {'workstream_id': self.board.id, 'name': 'December'}})
        after = self.domains()
        self.assertNotEqual(before['lookupValues'], after['lookupValues'])
        self.assertNotEqual(before['tasks'], after['tasks'])
        self.assertEqual(before['buckets'], after['buckets'])

    def test_a_renamed_bucket_is_noticed_by_open_windows(self):
        before = self.domains()
        self.apply({'kind': 'bucket.update', 'arguments': {'bucket_id': self.bucket.id, 'name': 'Admin'}})
        after = self.domains()
        self.assertNotEqual(before['buckets'], after['buckets'])
        self.assertNotEqual(before['tasks'], after['tasks'])


class ZuriStructuredReplyTests(_ZuriCase):
    def send(self, provider, responses):
        """Run one chat against `responses`, returning the reply and every request body."""
        setting = _setting(self.workspace.id)
        setting.ai_default_provider = provider
        setting.ai_enabled_providers = [provider]
        setting.save()
        sent = []
        queue = list(responses)

        class _Response:
            def __init__(self, body):
                self.body = body

            def read(self):
                return json.dumps(self.body).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            sent.append(json.loads(request.data.decode()))
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return _Response(item)

        keys = {'OPENAI_API_KEY': 'sk-test', 'DEEPSEEK_API_KEY': 'sk-test', 'ANTHROPIC_API_KEY': 'sk-test'}
        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', fake_urlopen), mock.patch.dict('os.environ', keys):
            response = self.client.post(
                reverse('workspace-ai-chat', args=[self.workspace.id]),
                data=json.dumps({'message': 'Add a task.'}), content_type='application/json',
            )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json(), sent

    def openai_body(self, content):
        return {'choices': [{'message': {'content': content}}]}

    def test_openai_compatible_providers_are_held_to_json(self):
        _, sent = self.send('deepseek', [self.openai_body('{"answer": "Hi", "actions": null}')])
        self.assertEqual(sent[0]['response_format'], {'type': 'json_object'})

    def test_a_model_without_json_mode_is_asked_without_it(self):
        refused = HTTPError('u', 400, 'Bad', {}, io.BytesIO(b'{"error": "response_format is not supported by this model"}'))
        reply, sent = self.send('openai', [refused, self.openai_body('{"answer": "Hi", "actions": null}')])
        self.assertEqual(reply['answer'], 'Hi')
        self.assertNotIn('response_format', sent[1])

    def test_an_empty_structured_reply_is_asked_again_in_prose(self):
        reply, sent = self.send('deepseek', [self.openai_body(''), self.openai_body('Plain answer.')])
        self.assertEqual(reply['answer'], 'Plain answer.')
        self.assertNotIn('response_format', sent[1])

    def test_claude_must_reply_through_the_tool_and_its_changes_arrive(self):
        body = {'content': [{'type': 'tool_use', 'name': 'reply', 'input': {
            'answer': 'Ready.', 'actions': [{'kind': 'task.create', 'arguments': {'title': 'Review'}}],
        }}]}
        reply, sent = self.send('claude', [body])
        self.assertEqual(sent[0]['tool_choice'], {'type': 'tool', 'name': 'reply'})
        self.assertEqual(reply['answer'], 'Ready.')
        self.assertEqual([item['summary'] for item in reply['pending_actions']], ['Create task "Review"'])

    def test_a_claude_reply_in_text_is_still_read(self):
        reply, _ = self.send('claude', [{'content': [{'type': 'text', 'text': 'Just words.'}]}])
        self.assertEqual(reply['answer'], 'Just words.')


class ZuriBatchAndUndoTests(_ZuriCase):
    def setUp(self):
        super().setUp()
        self.member = User.objects.create_user(username='fix-member@example.com', email='fix-member@example.com', password='secure-pass-123', first_name='Dana', last_name='Cole')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.board = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='November', slug='november')
        PlanBucket.objects.create(workspace=self.workspace, workstream=self.board, name='General')
        PlanBucket.objects.create(workspace=self.workspace, workstream=self.board, name='Publicity')
        self.tasks = [
            Task.objects.create(workspace=self.workspace, title=f'Task {index}', workstream_ref=self.board, workstream='November', bucket='General')
            for index in range(3)
        ]

    def member_ref(self):
        registry = PrivacyRegistry(self.workspace.id, self.owner)
        return registry.user_id_to_placeholder[self.member.id]

    def assignments(self):
        return self.propose(*[
            {'kind': 'task.update', 'arguments': {'task_id': task.id, 'assignee_ref': self.member_ref()}}
            for task in self.tasks
        ])['pending_actions']

    def batch(self, decision, ids):
        response = self.client.post(
            reverse('workspace-ai-action-batch', args=[self.workspace.id]),
            data=json.dumps({'decision': decision, 'ids': ids}), content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['results']

    def owners_of_tasks(self):
        return [Task.objects.get(id=task.id).assignee_id for task in self.tasks]

    def test_proposals_are_grouped_by_who_receives_them(self):
        self.assertEqual({item['group'] for item in self.assignments()}, {'Dana Cole'})

    def test_a_batch_sends_the_new_owner_one_notification(self):
        ids = [item['id'] for item in self.assignments()]
        results = self.batch('confirm', ids)
        self.assertEqual([item['ok'] for item in results], [True, True, True])
        self.assertEqual(self.owners_of_tasks(), [self.member.id] * 3)
        [notice] = WorkspaceNotification.objects.filter(recipient=self.member, kind='task_assigned')
        self.assertEqual(notice.title, 'You were assigned 3 tasks.')
        self.assertEqual(notice.body, 'Task 0; Task 1; Task 2')

    def test_only_the_chosen_proposals_run(self):
        ids = [item['id'] for item in self.assignments()]
        self.batch('confirm', ids[:2])
        self.assertEqual(self.owners_of_tasks(), [self.member.id, self.member.id, None])
        self.assertEqual(AiAction.objects.get(id=ids[2]).status, 'pending')

    def test_one_failure_does_not_stop_the_rest(self):
        ids = [item['id'] for item in self.assignments()]
        Task.objects.filter(id=self.tasks[0].id).delete()
        results = self.batch('confirm', ids)
        self.assertEqual([item['ok'] for item in results], [False, True, True])
        self.assertTrue(results[0]['error'])

    def test_assignments_can_be_undone_together(self):
        ids = [item['id'] for item in self.assignments()]
        self.batch('confirm', ids)
        self.assertEqual([item['ok'] for item in self.batch('undo', ids)], [True, True, True])
        self.assertEqual(self.owners_of_tasks(), [None, None, None])
        self.assertFalse(self.batch('undo', ids)[0]['ok'])

    def test_a_move_and_a_status_change_are_undone_exactly(self):
        task = self.tasks[0]
        [proposal] = self.propose({'kind': 'task.update', 'arguments': {'task_id': task.id, 'bucket': 'Publicity', 'status': 'done'}})['pending_actions']
        self.assertEqual(self.confirm(proposal['id']).status_code, 200)
        self.assertEqual(self.batch('undo', [proposal['id']])[0]['error'], '')
        task.refresh_from_db()
        self.assertEqual((task.bucket, task.status, task.progress_percent, task.workstream_ref_id), ('General', 'todo', 0, self.board.id))
        self.assertIsNone(task.actual_completion_date)

    def test_renames_and_an_archive_can_be_undone(self):
        proposals = self.propose(
            {'kind': 'workstream.update', 'arguments': {'workstream_id': self.board.id, 'name': 'December'}},
            {'kind': 'task.archive', 'arguments': {'task_id': self.tasks[1].id}},
        )['pending_actions']
        ids = [item['id'] for item in proposals]
        self.batch('confirm', ids)
        self.assertEqual([item['error'] for item in self.batch('undo', ids)], ['', ''])
        self.board.refresh_from_db()
        self.assertEqual(self.board.name, 'November')
        self.assertEqual(Task.objects.get(id=self.tasks[1].id).state, 'active')

    def test_undo_never_overwrites_a_later_change(self):
        [proposal] = self.propose({'kind': 'task.update', 'arguments': {'task_id': self.tasks[0].id, 'priority': 'high'}})['pending_actions']
        self.confirm(proposal['id'])
        Task.objects.filter(id=self.tasks[0].id).update(priority='urgent')
        [result] = self.batch('undo', [proposal['id']])
        self.assertIn('changed again', result['error'])
        self.assertEqual(Task.objects.get(id=self.tasks[0].id).priority, 'urgent')

    def test_another_person_cannot_decide_my_proposals(self):
        ids = [item['id'] for item in self.assignments()]
        manager = User.objects.create_user(username='fix-other@example.com', email='fix-other@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        self.client.force_login(manager)
        self.assertEqual({item['ok'] for item in self.batch('confirm', ids)}, {False})
        self.assertEqual(self.owners_of_tasks(), [None, None, None])


class ZuriMemberNotesTests(_ZuriCase):
    def setUp(self):
        super().setUp()
        self.member = User.objects.create_user(username='note-member@example.com', email='note-member@example.com', password='secure-pass-123', first_name='Dana', last_name='Cole')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        # The settings endpoint refuses to keep a provider enabled without a key.
        keys = mock.patch.dict('os.environ', {'OPENAI_API_KEY': 'sk-test-key'})
        keys.start()
        self.addCleanup(keys.stop)

    def save(self, notes):
        return self.client.patch(
            reverse('workspace-ai-settings', args=[self.workspace.id]),
            data=json.dumps({'ai_member_notes': notes}), content_type='application/json',
        )

    def test_the_owner_saves_notes_and_zuri_reads_them_without_names(self):
        saved = self.save({str(self.member.id): '  Dana runs   publicity, call 0712345678 ', '999999': 'nobody', str(self.owner.id): ''})
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(list(saved.json()['settings']['ai_member_notes']), [str(self.member.id)])
        _, body = self.chat({'message': 'Who should take the posts?'})
        [note] = [member['handles'] for member in self.snapshot(body)['members'] if 'handles' in member]
        self.assertNotIn('Dana', note)
        self.assertIn('runs publicity, call [PHONE_1]', note)

    def test_a_member_can_neither_read_nor_change_the_notes(self):
        self.save({str(self.member.id): 'Publicity'})
        self.client.force_login(self.member)
        seen = self.client.get(reverse('workspace-ai-settings', args=[self.workspace.id])).json()['settings']
        self.assertNotIn('ai_member_notes', seen)
        self.assertEqual(self.save({str(self.member.id): 'Everything'}).status_code, 403)

    def test_an_overlong_note_is_refused(self):
        self.assertEqual(self.save({str(self.member.id): 'x' * 201}).status_code, 400)

    def test_saving_other_settings_keeps_the_notes(self):
        self.save({str(self.member.id): 'Publicity'})
        self.client.patch(reverse('workspace-ai-settings', args=[self.workspace.id]), data=json.dumps({'ai_daily_limit': 5}), content_type='application/json')
        self.assertEqual(_setting(self.workspace.id).ai_member_notes, {str(self.member.id): 'Publicity'})


class ZuriAdditionActionTests(_ZuriCase):
    def setUp(self):
        super().setUp()
        self.member = User.objects.create_user(username='add-member@example.com', email='add-member@example.com', password='secure-pass-123', first_name='Dana', last_name='Cole')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.board = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Operations', slug='operations')
        self.task = Task.objects.create(workspace=self.workspace, title='Plan', workstream_ref=self.board, workstream='Operations', bucket='Backlog')

    def ref(self, user):
        return PrivacyRegistry(self.workspace.id, self.owner).user_id_to_placeholder[user.id]

    def apply(self, action):
        result = self.propose(action)
        self.assertEqual(len(result['pending_actions']), 1, result.get('action_error'))
        response = self.confirm(result['pending_actions'][0]['id'])
        self.assertEqual(response.status_code, 200, response.content)
        return result['pending_actions'][0]['summary']

    def batch(self, ids):
        return self.client.post(
            reverse('workspace-ai-action-batch', args=[self.workspace.id]),
            data=json.dumps({'decision': 'confirm', 'ids': ids}), content_type='application/json',
        ).json()['results']

    def test_a_workstream_is_created(self):
        self.apply({'kind': 'workstream.create', 'arguments': {'name': 'December Strategy'}})
        self.assertTrue(LookupValue.objects.filter(workspace=self.workspace, kind='workstream', name='December Strategy').exists())
        again = self.propose({'kind': 'workstream.create', 'arguments': {'name': 'December Strategy'}})
        self.assertIn('already', again['action_error'])

    def test_a_new_bucket_can_take_tasks_in_the_same_batch(self):
        result = self.propose(
            {'kind': 'task.update', 'arguments': {'task_id': self.task.id, 'bucket': 'Outreach'}},
            {'kind': 'bucket.create', 'arguments': {'name': 'Outreach', 'workstream_id': self.board.id}},
        )
        proposals = result['pending_actions']
        self.assertEqual([item['kind'] for item in proposals], ['bucket.create', 'task.update'], result.get('action_error'))
        self.assertEqual(proposals[0]['summary'], 'Create bucket "Outreach" on Operations')
        self.assertEqual([item['ok'] for item in self.batch([item['id'] for item in proposals])], [True, True])
        self.task.refresh_from_db()
        self.assertEqual(self.task.bucket, 'Outreach')

    def test_a_move_fails_when_its_new_bucket_was_left_out(self):
        proposals = self.propose(
            {'kind': 'bucket.create', 'arguments': {'name': 'Outreach', 'workstream_id': self.board.id}},
            {'kind': 'task.update', 'arguments': {'task_id': self.task.id, 'bucket': 'Outreach'}},
        )['pending_actions']
        response = self.confirm(proposals[1]['id'])
        self.assertEqual(response.status_code, 409)
        self.assertIn('Confirm the new bucket first', response.json()['error'])
        self.assertFalse(PlanBucket.objects.filter(name='Outreach').exists())

    def test_a_comment_is_added(self):
        self.apply({'kind': 'task.comment', 'arguments': {'task_id': self.task.id, 'body': 'Waiting on the venue.'}})
        self.assertEqual(TaskComment.objects.get(task=self.task).body, 'Waiting on the venue.')

    def test_a_task_goes_to_several_people_and_can_be_undone(self):
        action = {'kind': 'task.update', 'arguments': {'task_id': self.task.id, 'assignee_refs': ['me', self.ref(self.member)]}}
        [proposal] = self.propose(action)['pending_actions']
        self.assertIn('assignees: ', proposal['summary'])
        self.assertEqual(self.confirm(proposal['id']).status_code, 200)
        self.assertEqual([user.id for user in Task.objects.get(id=self.task.id).assignee_users()], [self.owner.id, self.member.id])
        undo = self.client.post(reverse('workspace-ai-action', args=[self.workspace.id, proposal['id']]), data=json.dumps({'decision': 'undo'}), content_type='application/json')
        self.assertEqual(undo.status_code, 200, undo.content)
        self.assertEqual(Task.objects.get(id=self.task.id).assignee_users(), [])

    def test_an_event_lands_at_the_readers_local_time(self):
        response, body = self.chat(
            {'message': 'Book it.', 'timezone': 'Africa/Lagos'},
            answer=json.dumps({'answer': 'Ready.', 'actions': [{'kind': 'event.create', 'arguments': {'title': 'Checkpoint', 'start_at': '2026-12-02T10:00', 'end_at': '2026-12-02T11:00'}}]}),
        )
        self.assertEqual(self.snapshot(body)['timezone'], 'Africa/Lagos')
        [proposal] = response.json()['pending_actions']
        self.assertIn('02 Dec 2026 10:00 to 11:00', proposal['summary'])
        self.assertEqual(self.confirm(proposal['id']).status_code, 200)
        event = CalendarEvent.objects.get(workspace=self.workspace, title='Checkpoint')
        self.assertEqual(event.start_at.astimezone(datetime_timezone.utc).hour, 9)

    def test_an_unknown_time_zone_falls_back(self):
        response, body = self.chat({'message': 'Hello', 'timezone': 'Mars/Olympus'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.snapshot(body)['timezone'], 'Europe/London')

    def test_a_follow_up_is_created_for_someone(self):
        self.apply({'kind': 'follow_up.create', 'arguments': {'note': 'Chase the proposal', 'due_date': '2026-12-03', 'task_id': self.task.id, 'assignee_ref': self.ref(self.member)}})
        follow_up = FollowUp.objects.get(workspace=self.workspace)
        self.assertEqual((follow_up.note, follow_up.assigned_to_id, follow_up.task_id), ('Chase the proposal', self.member.id, self.task.id))

    def test_a_member_cannot_create_boards_or_buckets(self):
        self.client.force_login(self.member)
        setting = _setting(self.workspace.id)
        setting.ai_user_ids = [self.member.id]
        setting.save()
        Membership.objects.filter(workspace=self.workspace, user=self.member).update(permissions=['use_ai'])
        result = self.propose(
            {'kind': 'workstream.create', 'arguments': {'name': 'Mine'}},
            {'kind': 'bucket.create', 'arguments': {'name': 'Mine', 'workstream_id': self.board.id}},
        )
        self.assertEqual(result['pending_actions'], [])

    def test_bad_requests_are_explained(self):
        result = self.propose(
            {'kind': 'event.create', 'arguments': {'title': 'Backwards', 'start_at': '2026-12-02T11:00', 'end_at': '2026-12-02T10:00'}},
            {'kind': 'task.comment', 'arguments': {'task_id': 999999, 'body': 'x'}},
            {'kind': 'follow_up.create', 'arguments': {'note': ''}},
            {'kind': 'task.update', 'arguments': {'task_id': self.task.id, 'assignee_refs': []}},
        )
        self.assertEqual(result['pending_actions'], [])
        for expected in ('End time', 'Task was not found', 'needs a note', 'between 1 and 10 people'):
            self.assertIn(expected, result['action_error'])


class PartialAnswerTests(SimpleTestCase):
    def test_the_answer_is_read_out_of_an_unfinished_reply(self):
        for raw, expected in (
            ('', ''),
            ('{"ans', ''),
            ('{"answer": "Hel', 'Hel'),
            ('{"answer": "A line\\', 'A line'),
            ('{"answer": "A line\\nTwo \\u00', 'A line\nTwo '),
            ('{"answer": "Say \\"hi\\"", "actions": [', 'Say "hi"'),
            ('```json\n{"answer": "Fenced', 'Fenced'),
            ('``', ''),
            ('Plain words', 'Plain words'),
            ('{"answer": "Face \\ud83d', 'Face '),
        ):
            self.assertEqual(partial_answer(raw), expected, raw)

    def test_a_half_delivered_placeholder_is_not_shown(self):
        names = {'[MEMBER_1]': 'Greg Stone'}
        self.assertEqual(visible_reply('{"answer": "Ask [MEMB', names), 'Ask ')
        self.assertEqual(visible_reply('{"answer": "Ask [MEMBER_1] now', names), 'Ask Greg Stone now')


class ZuriStreamingTests(_ZuriCase):
    def stream(self, provider, *responses):
        setting = _setting(self.workspace.id)
        setting.ai_default_provider = provider
        setting.ai_enabled_providers = [provider]
        setting.save()
        sent = []
        queue = list(responses)

        class _Response(io.BytesIO):
            pass

        def fake_urlopen(request, timeout=None):
            sent.append(json.loads(request.data.decode()))
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return _Response(item)

        keys = {'DEEPSEEK_API_KEY': 'sk-test', 'ANTHROPIC_API_KEY': 'sk-test', 'OPENAI_API_KEY': 'sk-test'}
        with mock.patch('tasks.workspace_tools.urlrequest.urlopen', fake_urlopen), mock.patch.dict('os.environ', keys):
            response = self.client.post(
                reverse('workspace-ai-chat', args=[self.workspace.id]),
                data=json.dumps({'message': 'Add a task.', 'stream': True}), content_type='application/json',
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Content-Type'], 'application/x-ndjson')
            events = [json.loads(line) for line in b''.join(response.streaming_content).splitlines()]
        return events, sent

    def sse(self, *events):
        return ''.join(f'data: {json.dumps(event)}\n\n' for event in events).encode() + b'data: [DONE]\n\n'

    def deltas(self, *pieces):
        return [{'choices': [{'delta': {'content': piece}}]} for piece in pieces]

    def test_the_text_arrives_in_pieces_and_the_changes_at_the_end(self):
        self.owner.first_name, self.owner.last_name = 'Greg', 'Stone'
        self.owner.save()
        ref = PrivacyRegistry(self.workspace.id, self.owner).actor_ref
        reply = json.dumps({'answer': f'Ready for {ref}.', 'actions': [{'kind': 'task.create', 'arguments': {'title': 'Review'}}]})
        cut = reply.index(ref) + 4
        pieces = (reply[:14], reply[14:cut], reply[cut:])
        usage = {'choices': [], 'usage': {'prompt_tokens': 40, 'completion_tokens': 9}}
        events, sent = self.stream('deepseek', self.sse(*self.deltas(*pieces), usage))
        self.assertTrue(sent[0]['stream'])
        self.assertEqual(''.join(event['text'] for event in events if event['type'] == 'delta'), 'Ready for Greg Stone.')
        self.assertNotIn('MEMB', json.dumps(events))
        done = events[-1]
        self.assertEqual(done['type'], 'done')
        self.assertEqual([item['summary'] for item in done['pending_actions']], ['Create task "Review"'])
        self.assertEqual(AiUsage.objects.get(user=self.owner).prompt_tokens, 40)

    def test_a_claude_tool_reply_streams_too(self):
        reply = json.dumps({'answer': 'Hello there.', 'actions': None})
        body = self.sse(
            {'type': 'message_start', 'message': {'usage': {'input_tokens': 12}}},
            {'type': 'content_block_delta', 'delta': {'type': 'input_json_delta', 'partial_json': reply[:20]}},
            {'type': 'content_block_delta', 'delta': {'type': 'input_json_delta', 'partial_json': reply[20:]}},
            {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 4}},
        )
        events, _ = self.stream('claude', body)
        self.assertEqual(events[-1]['answer'], 'Hello there.')
        self.assertEqual(AiUsage.objects.get(user=self.owner).completion_tokens, 4)

    def test_a_provider_that_answers_in_one_piece_is_still_read(self):
        whole = json.dumps({'choices': [{'message': {'content': '{"answer": "All at once", "actions": null}'}}]}).encode()
        events, _ = self.stream('openai', whole)
        self.assertEqual([event['type'] for event in events], ['done'])
        self.assertEqual(events[0]['answer'], 'All at once')

    def test_a_model_that_cannot_stream_is_asked_without_it(self):
        refused = HTTPError('u', 400, 'Bad', {}, io.BytesIO(b'{"error": "stream is not supported"}'))
        whole = json.dumps({'choices': [{'message': {'content': 'Fine.'}}]}).encode()
        events, sent = self.stream('openai', refused, whole)
        self.assertEqual(events[-1]['answer'], 'Fine.')
        self.assertNotIn('stream', sent[1])

    def test_a_provider_failure_is_reported_in_the_stream(self):
        failed = HTTPError('u', 401, 'No', {}, io.BytesIO(b''))
        events, _ = self.stream('deepseek', failed)
        self.assertEqual(events[-1]['type'], 'error')
        self.assertEqual(events[-1]['code'], 'ai_provider_unauthorized')

    def test_a_refusal_before_the_provider_is_an_ordinary_error(self):
        response = self.client.post(
            reverse('workspace-ai-chat', args=[self.workspace.id]),
            data=json.dumps({'message': 'Mail a@acme.co.uk', 'stream': True}), content_type='application/json',
        )
        self.assertIn(response.status_code, (400, 503))
        self.assertFalse(response.streaming)


class ZuriWebSearchTests(_ZuriCase):
    def ask(self, payload, **search):
        with mock.patch('tasks.workspace_tools.search_web', **search) as searched:
            response, body = self.chat(payload)
        self.assertEqual(response.status_code, 200)
        return response.json(), body['messages'][0]['content'], searched

    def test_the_switch_searches_and_gives_zuri_the_sources(self):
        source = {'title': 'Hall A', 'url': 'https://example.com/a', 'snippet': 'Seats forty.'}
        reply, prompt, searched = self.ask({'message': 'Find a venue', 'web_search': True}, return_value=[source])
        self.assertEqual(searched.call_args.args[-1], 'Find a venue')
        self.assertIn('Seats forty.', prompt)
        self.assertEqual(reply['web_search'], {'ok': True, 'sources': [{'title': 'Hall A', 'url': 'https://example.com/a'}]})

    def test_nothing_is_searched_unless_asked(self):
        reply, _, searched = self.ask({'message': 'What events are on?'}, return_value=[])
        searched.assert_not_called()
        self.assertIsNone(reply['web_search'])

    def test_a_failed_search_is_reported_and_not_made_up(self):
        reply, prompt, _ = self.ask({'message': 'Find a venue', 'web_search': True}, side_effect=SearchError('No credit.'))
        self.assertEqual(reply['web_search'], {'ok': False, 'reason': 'No credit.'})
        self.assertIn('do not invent search results', prompt)

    def test_member_names_never_reach_the_search(self):
        self.owner.first_name = 'Gregory'
        self.owner.save()
        _, _, searched = self.ask({'message': 'Find what Gregory asked about', 'web_search': True}, return_value=[])
        self.assertNotIn('Gregory', searched.call_args.args[-1])


class ZuriNoCapacityTests(_ZuriCase):
    def setUp(self):
        super().setUp()
        self.member = User.objects.create_user(username='full-member@example.com', email='full-member@example.com', password='secure-pass-123', first_name='Dana', last_name='Cole')
        self.membership = Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.task = Task.objects.create(workspace=self.workspace, title='Plan', bucket='Backlog')

    def mark(self, full=True):
        return self.client.patch(
            reverse('member-detail', args=[self.workspace.id, self.member.id]),
            data=json.dumps({'no_capacity': full}), content_type='application/json',
        )

    def ref(self):
        return PrivacyRegistry(self.workspace.id, self.owner).user_id_to_placeholder[self.member.id]

    def assign(self, **extra):
        return {'kind': 'task.update', 'arguments': {'task_id': self.task.id, 'assignee_ref': self.ref(), **extra}}

    def test_the_owner_marks_a_member_full_without_removing_them(self):
        response = self.mark()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()['member']['no_capacity'])
        self.assertTrue(Membership.objects.get(id=self.membership.id).no_capacity)
        self.assertEqual(self.mark(False).json()['member']['no_capacity'], False)

    def test_only_true_or_false_is_accepted_and_members_cannot_set_it(self):
        self.assertEqual(self.mark('yes').status_code, 400)
        self.client.force_login(self.member)
        self.assertEqual(self.mark().status_code, 403)

    def test_zuri_is_told_and_cannot_give_them_work(self):
        self.mark()
        _, body = self.chat({'message': 'Who can take this?'})
        flags = {member['ref']: member['no_capacity'] for member in self.snapshot(body)['members']}
        self.assertTrue(flags[self.ref()])
        result = self.propose(
            self.assign(),
            {'kind': 'task.create', 'arguments': {'title': 'New', 'assignee_refs': ['me', self.ref()]}},
            {'kind': 'follow_up.create', 'arguments': {'note': 'Chase', 'assignee_ref': self.ref()}},
        )
        self.assertEqual(result['pending_actions'], [])
        self.assertIn('Dana Cole is marked as having no capacity', result['action_error'])

    def test_work_they_already_have_can_still_be_changed(self):
        self.task.assignee = self.member
        self.task.save()
        self.mark()
        result = self.propose(self.assign(priority='high'))
        self.assertEqual(len(result['pending_actions']), 1, result.get('action_error'))

    def test_marking_them_full_stops_a_waiting_proposal(self):
        [proposal] = self.propose(self.assign())['pending_actions']
        self.mark()
        response = self.confirm(proposal['id'])
        self.assertEqual(response.status_code, 409)
        self.assertIsNone(Task.objects.get(id=self.task.id).assignee_id)

    def test_you_can_still_assign_them_yourself(self):
        self.mark()
        response = self.client.patch(f'/api/tasks/{self.task.id}/', data=json.dumps({'assignee_id': self.member.id}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)


class ZuriSeesEverythingTests(_ZuriCase):
    def setUp(self):
        super().setUp()
        self.member = User.objects.create_user(username='see-member@example.com', email='see-member@example.com', password='secure-pass-123', first_name='Dana', last_name='Cole')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.board = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='Daily operations', slug='daily-operations')
        self.task = Task.objects.create(
            workspace=self.workspace, title='Morning stand-up', workstream_ref=self.board, bucket='Backlog', recurrence='daily',
            description='Call Dana on 0712345678', status='blocked', blocker_details='Waiting for the room',
        )
        self.subtask = TaskSubtask.objects.create(task=self.task, title='Book the room')

    def read(self, **payload):
        _, body = self.chat({'message': 'Plan my week.', **payload})
        return self.snapshot(body)

    def planner_item(self, owner, title):
        planner = PersonalPlanner.objects.create(workspace=self.workspace, owner=owner, name=f'{title} list')
        return PersonalTask.objects.create(planner=planner, owner=owner, title=title)

    def test_a_task_arrives_with_its_detail_and_hidden_personal_data(self):
        [row] = self.read()['tasks']
        self.assertEqual((row['repeats'], row['blocker']), ('daily', 'Waiting for the room'))
        self.assertEqual(row['subtasks'], [{'id': self.subtask.id, 'title': 'Book the room', 'done': False}])
        self.assertNotIn('0712345678', row['description'])
        self.assertNotIn('Dana', row['description'])

    def test_the_calendar_and_open_follow_ups_are_included(self):
        soon = timezone.now() + timedelta(days=2)
        CalendarEvent.objects.create(workspace=self.workspace, title='Checkpoint', start_at=soon, end_at=soon + timedelta(hours=1), created_by=self.owner)
        FollowUp.objects.create(workspace=self.workspace, note='Chase the venue', created_by=self.owner)
        FollowUp.objects.create(workspace=self.workspace, note='Finished', created_by=self.owner, status='completed')
        snapshot = self.read()
        self.assertEqual([event['title'] for event in snapshot['calendar']], ['Checkpoint'])
        self.assertEqual([item['note'] for item in snapshot['follow_ups']], ['Chase the venue'])

    def test_only_the_readers_own_planner_is_read(self):
        self.planner_item(self.owner, 'Draft the budget')
        self.planner_item(self.member, 'See the doctor')
        snapshot = self.read()
        self.assertEqual([item['title'] for item in snapshot['my_planner']['items']], ['Draft the budget'])
        self.assertNotIn('doctor', json.dumps(snapshot))

    def test_open_work_is_kept_when_there_is_too_much_to_send(self):
        for index in range(5):
            Task.objects.create(workspace=self.workspace, title=f'Done {index}', status='done', progress_percent=100)
        registry = PrivacyRegistry(self.workspace.id, self.owner)
        snapshot = build_workspace_snapshot(self.workspace.id, self.owner, registry, task_chars=500)
        self.assertEqual(snapshot['tasks'][0]['title'], 'Morning stand-up')
        self.assertLess(len(snapshot['tasks']), 6)
        self.assertEqual(snapshot['task_count'], 6)

    def test_a_small_model_is_given_less(self):
        self.assertLess(task_budget('moonshot-v1-8k'), task_budget('moonshot-v1-32k'))
        self.assertEqual(task_budget('deepseek-v4-flash'), task_budget('claude-sonnet-5'))


class ZuriWiderEditTests(ZuriSeesEverythingTests):
    def apply(self, action):
        result = self.propose(action)
        self.assertEqual(len(result['pending_actions']), 1, result.get('action_error'))
        response = self.confirm(result['pending_actions'][0]['id'])
        self.assertEqual(response.status_code, 200, response.content)
        return result['pending_actions'][0]

    def refused(self, action):
        result = self.propose(action)
        self.assertEqual(result['pending_actions'], [])
        return result['action_error']

    def test_subtasks_are_added_and_ticked(self):
        self.apply({'kind': 'subtask.create', 'arguments': {'task_id': self.task.id, 'title': 'Send agenda', 'assignee_ref': 'me'}})
        self.assertEqual(TaskSubtask.objects.get(title='Send agenda').assignee_id, self.owner.id)
        self.apply({'kind': 'subtask.update', 'arguments': {'subtask_id': self.subtask.id, 'completed': True}})
        self.assertTrue(TaskSubtask.objects.get(id=self.subtask.id).completed)

    def test_a_routine_is_changed_and_can_be_undone(self):
        proposal = self.apply({'kind': 'task.update', 'arguments': {'task_id': self.task.id, 'recurrence': 'weekly'}})
        self.assertEqual(Task.objects.get(id=self.task.id).recurrence, 'weekly')
        undo = self.client.post(reverse('workspace-ai-action', args=[self.workspace.id, proposal['id']]), data=json.dumps({'decision': 'undo'}), content_type='application/json')
        self.assertEqual(undo.status_code, 200, undo.content)
        self.assertEqual(Task.objects.get(id=self.task.id).recurrence, 'daily')

    def test_a_follow_up_is_completed(self):
        follow_up = FollowUp.objects.create(workspace=self.workspace, note='Chase', created_by=self.owner)
        self.apply({'kind': 'follow_up.update', 'arguments': {'follow_up_id': follow_up.id, 'status': 'completed'}})
        self.assertEqual(FollowUp.objects.get(id=follow_up.id).status, 'completed')

    def test_a_bucket_with_open_work_is_not_archived_but_an_empty_one_is(self):
        busy = PlanBucket.objects.create(workspace=self.workspace, workstream=self.board, name='Backlog')
        empty = PlanBucket.objects.create(workspace=self.workspace, workstream=self.board, name='Old')
        self.assertIn('1 open task', self.refused({'kind': 'bucket.archive', 'arguments': {'bucket_id': busy.id}}))
        proposal = self.apply({'kind': 'bucket.archive', 'arguments': {'bucket_id': empty.id}})
        self.assertFalse(PlanBucket.objects.get(id=empty.id).is_active)
        self.client.post(reverse('workspace-ai-action', args=[self.workspace.id, proposal['id']]), data=json.dumps({'decision': 'undo'}), content_type='application/json')
        self.assertTrue(PlanBucket.objects.get(id=empty.id).is_active)

    def test_a_workstream_is_archived_once_its_work_is_done(self):
        self.assertIn('open task', self.refused({'kind': 'workstream.archive', 'arguments': {'workstream_id': self.board.id}}))
        Task.objects.filter(id=self.task.id).update(status='done')
        self.apply({'kind': 'workstream.archive', 'arguments': {'workstream_id': self.board.id}})
        self.assertFalse(LookupValue.objects.get(id=self.board.id).is_active)

    def test_the_readers_planner_is_edited_and_nobody_elses(self):
        self.apply({'kind': 'planner.create', 'arguments': {'title': 'Review numbers', 'due_date': '2026-12-02'}})
        item = PersonalTask.objects.get(title='Review numbers')
        self.assertEqual(item.owner_id, self.owner.id)
        self.apply({'kind': 'planner.update', 'arguments': {'item_id': item.id, 'done': True}})
        self.assertTrue(PersonalTask.objects.get(id=item.id).is_done)
        theirs = self.planner_item(self.member, 'Private')
        self.assertIn('not on your planner', self.refused({'kind': 'planner.update', 'arguments': {'item_id': theirs.id, 'done': True}}))


class ZuriSchedulingTests(_ZuriCase):
    def setUp(self):
        super().setUp()
        self.member = User.objects.create_user(username='plan-member@example.com', email='plan-member@example.com', password='secure-pass-123', first_name='Dana', last_name='Cole')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')
        self.board = LookupValue.objects.create(workspace=self.workspace, kind='workstream', name='December', slug='december')
        self.general = PlanBucket.objects.create(workspace=self.workspace, workstream=self.board, name='General', position=0)
        self.publicity = PlanBucket.objects.create(workspace=self.workspace, workstream=self.board, name='Publicity', position=1)
        self.today = timezone.localdate()
        self.monday = self.today - timedelta(days=self.today.weekday())

    def task(self, title, **extra):
        extra.setdefault('bucket', 'General')
        return Task.objects.create(workspace=self.workspace, title=title, workstream_ref=self.board, assignee=self.owner, **extra)

    def ref(self, user):
        return PrivacyRegistry(self.workspace.id, self.owner).user_id_to_placeholder[user.id]

    def decide(self, action_id, decision='confirm'):
        return self.client.post(reverse('workspace-ai-action', args=[self.workspace.id, action_id]), data=json.dumps({'decision': decision}), content_type='application/json')

    def batch(self, ids):
        return self.client.post(reverse('workspace-ai-action-batch', args=[self.workspace.id]), data=json.dumps({'decision': 'confirm', 'ids': ids}), content_type='application/json').json()['results']

    def test_the_weekly_summary_counts_only_this_weeks_work(self):
        self.task('Overdue', due_date=self.today - timedelta(days=9), estimate_minutes=60)
        self.task('Sunday', due_date=self.monday + timedelta(days=6))
        self.task('Under way', due_date=self.monday + timedelta(days=40), status='in_progress', estimate_minutes=30)
        self.task('Next month', due_date=self.monday + timedelta(days=30))
        self.task('Someday')
        response = self.client.get(f'/api/workspaces/{self.workspace.id}/tasks/?summary=true')
        [row] = [item for item in response.json()['summary']['by_owner'] if item['assignee_id'] == self.owner.id]
        self.assertEqual((row['open'], row['week_open'], row['week_estimated_open'], row['week_estimated_minutes'], row['unscheduled']), (5, 3, 2, 90, 1))

    def test_zuri_sees_each_persons_load_by_week(self):
        task = self.task('Prepare', due_date=self.monday + timedelta(days=8), estimate_minutes=120)
        task.supporters.add(self.member, through_defaults={'added_by': self.owner})
        self.task('Someday')
        _, body = self.chat({'message': 'Plan the fortnight.'})
        snapshot = self.snapshot(body)
        loads = {member['ref']: member['workload'] for member in snapshot['members']}
        mine = loads[self.ref(self.owner)]
        self.assertEqual((mine['weeks'][1]['due_hours'], mine['weeks'][1]['tasks'], mine['undated_tasks']), (2.0, 1, 1))
        self.assertEqual(loads[self.ref(self.member)]['weeks'][1]['due_hours'], 2.0)
        row = next(item for item in snapshot['tasks'] if item['id'] == task.id)
        self.assertEqual((row['estimate_minutes'], row['supporter_refs']), (120, [self.ref(self.member)]))

    def test_time_and_assistants_go_in_their_fields_and_can_be_undone(self):
        task = self.task('Confirm the date - 1 hr - Dana assisting')
        [proposal] = self.propose({'kind': 'task.update', 'arguments': {
            'task_id': task.id, 'title': 'Confirm the date', 'estimate_minutes': 90, 'supporter_refs': [self.ref(self.member)],
        }})['pending_actions']
        self.assertIn('assistants: Dana Cole', proposal['summary'])
        self.assertIn('estimate: 1h 30m', proposal['summary'])
        self.assertEqual(self.decide(proposal['id']).status_code, 200)
        task.refresh_from_db()
        self.assertEqual((task.estimate_minutes, list(task.supporters.values_list('id', flat=True))), (90, [self.member.id]))
        self.assertEqual(self.decide(proposal['id'], 'undo').status_code, 200)
        task.refresh_from_db()
        self.assertEqual((task.estimate_minutes, list(task.supporters.all())), (None, []))

    def test_someone_with_no_capacity_cannot_be_made_an_assistant(self):
        Membership.objects.filter(user=self.member).update(no_capacity=True)
        task = self.task('Help')
        result = self.propose({'kind': 'task.update', 'arguments': {'task_id': task.id, 'supporter_refs': [self.ref(self.member)]}})
        self.assertIn('no capacity', result['action_error'])

    def test_buckets_are_reordered_and_put_back(self):
        [proposal] = self.propose({'kind': 'bucket.reorder', 'arguments': {'bucket_ids': [self.publicity.id]}})['pending_actions']
        self.assertEqual(self.decide(proposal['id']).status_code, 200)
        order = lambda: list(PlanBucket.objects.filter(workstream=self.board).order_by('position').values_list('name', flat=True))
        self.assertEqual(order(), ['Publicity', 'General'])
        self.assertEqual(self.decide(proposal['id'], 'undo').status_code, 200)
        self.assertEqual(order(), ['General', 'Publicity'])

    def test_a_bucket_is_deleted_and_its_tasks_move(self):
        task = self.task('Post', bucket='Publicity')
        refused = self.propose({'kind': 'bucket.delete', 'arguments': {'bucket_id': self.publicity.id}})
        self.assertIn('holds 1 task', refused['action_error'])
        [proposal] = self.propose({'kind': 'bucket.delete', 'arguments': {'bucket_id': self.publicity.id, 'move_to_bucket_id': self.general.id}})['pending_actions']
        self.assertIn('cannot be undone', proposal['summary'])
        self.assertEqual(proposal['group'], 'Deletions')
        self.assertEqual(self.decide(proposal['id']).status_code, 200)
        self.assertFalse(PlanBucket.objects.filter(id=self.publicity.id).exists())
        task.refresh_from_db()
        self.assertEqual(task.bucket, 'General')

    def test_only_the_owner_may_delete_a_bucket(self):
        manager = User.objects.create_user(username='plan-manager@example.com', email='plan-manager@example.com', password='secure-pass-123')
        Membership.objects.create(workspace=self.workspace, user=manager, role='manager')
        self.client.force_login(manager)
        result = self.propose({'kind': 'bucket.delete', 'arguments': {'bucket_id': self.publicity.id}})
        self.assertIn('owner', result['action_error'])

    def test_moving_the_tasks_first_lets_a_bucket_be_archived_in_one_batch(self):
        task = self.task('Post', bucket='Publicity')
        result = self.propose(
            {'kind': 'bucket.archive', 'arguments': {'bucket_id': self.publicity.id}},
            {'kind': 'task.update', 'arguments': {'task_id': task.id, 'bucket': 'General'}},
        )
        proposals = result['pending_actions']
        self.assertEqual([item['kind'] for item in proposals], ['task.update', 'bucket.archive'], result.get('action_error'))
        self.assertEqual([item['ok'] for item in self.batch([item['id'] for item in proposals])], [True, True])
        self.assertFalse(PlanBucket.objects.get(id=self.publicity.id).is_active)

