from django.test import TestCase

from .models import Membership, User, Workspace, WorkspaceSetting
from .ai_actions import build_workspace_snapshot, PrivacyRegistry


class TestWorkspaceAiSnapshotStruggles(TestCase):
    def test_owner_sees_recent_struggles(self):
        workspace = Workspace.objects.create(name='Test Workspace', location='New York')
        owner = User.objects.create_user(username='owner', email='owner@example.com', password='pass')
        Membership.objects.create(workspace=workspace, user=owner, role='owner')

        setting = WorkspaceSetting.objects.create(
            workspace=workspace,
            ai_struggles=[
                'High turnover in Q2',
                'Delayed project deliveries last quarter',
            ],
        )

        registry = PrivacyRegistry(workspace.id, owner)
        snapshot = build_workspace_snapshot(workspace.id, owner, registry)

        assert 'recent_struggles' in snapshot
        assert snapshot['recent_struggles'] == setting.ai_struggles

    def test_manager_sees_empty_recent_struggles(self):
        workspace = Workspace.objects.create(name='Test Workspace', location='New York')
        manager = User.objects.create_user(username='manager', email='manager@example.com', password='pass')
        Membership.objects.create(workspace=workspace, user=manager, role='manager')

        setting = WorkspaceSetting.objects.create(
            workspace=workspace,
            ai_struggles=[
                'High turnover in Q2',
                'Delayed project deliveries last quarter',
            ],
        )

        registry = PrivacyRegistry(workspace.id, manager)
        snapshot = build_workspace_snapshot(workspace.id, manager, registry)

        assert 'recent_struggles' in snapshot
        assert snapshot['recent_struggles'] == []

    def test_member_sees_empty_recent_struggles(self):
        workspace = Workspace.objects.create(name='Test Workspace', location='New York')
        member = User.objects.create_user(username='member', email='member@example.com', password='pass')
        Membership.objects.create(workspace=workspace, user=member, role='member')

        setting = WorkspaceSetting.objects.create(
            workspace=workspace,
            ai_struggles=[
                'High turnover in Q2',
                'Delayed project deliveries last quarter',
            ],
        )

        registry = PrivacyRegistry(workspace.id, member)
        snapshot = build_workspace_snapshot(workspace.id, member, registry)

        assert 'recent_struggles' in snapshot
        assert snapshot['recent_struggles'] == []

    def test_owner_with_empty_ai_struggles(self):
        workspace = Workspace.objects.create(name='Test Workspace', location='New York')
        owner = User.objects.create_user(username='owner', email='owner@example.com', password='pass')
        Membership.objects.create(workspace=workspace, user=owner, role='owner')

        setting = WorkspaceSetting.objects.create(
            workspace=workspace,
            ai_struggles=[],
        )

        registry = PrivacyRegistry(workspace.id, owner)
        snapshot = build_workspace_snapshot(workspace.id, owner, registry)

        assert 'recent_struggles' in snapshot
        assert snapshot['recent_struggles'] == []

    def test_owner_with_no_workspace_settings(self):
        workspace = Workspace.objects.create(name='Test Workspace', location='New York')
        owner = User.objects.create_user(username='owner', email='owner@example.com', password='pass')
        Membership.objects.create(workspace=workspace, user=owner, role='owner')

        registry = PrivacyRegistry(workspace.id, owner)
        snapshot = build_workspace_snapshot(workspace.id, owner, registry)

        assert 'recent_struggles' in snapshot
        assert snapshot['recent_struggles'] == []
