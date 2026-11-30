from datetime import date

from django.test import TestCase
from django.utils import timezone

from .models import Membership, User, Workspace
from .ai_actions import (
    PrivacyRegistry,
    build_workspace_snapshot,
)


class TestWorkspaceAiSnapshotContext(TestCase):
    def setUp(self):
        self.workspace = Workspace.objects.create(
            name='Test Workspace',
            slug='test-workspace',
            location='New York Office',
        )
        self.owner = User.objects.create_user(
            username='owner',
            email='owner@example.com',
            first_name='Owner',
            last_name='User',
        )
        self.member = User.objects.create_user(
            username='member',
            email='member@example.com',
            first_name='Member',
            last_name='User',
        )
        Membership.objects.create(
            workspace=self.workspace,
            user=self.owner,
            role='owner',
            daily_capacity_minutes=480,
            weekly_capacity_minutes=2400,
        )
        Membership.objects.create(
            workspace=self.workspace,
            user=self.member,
            role='member',
            daily_capacity_minutes=420,
            weekly_capacity_minutes=2100,
        )

    def test_owner_snapshot_includes_location_and_capacity(self):
        actor = self.owner
        registry = PrivacyRegistry(self.workspace.id, actor)
        snapshot = build_workspace_snapshot(self.workspace.id, actor, registry)

        assert snapshot['actor_is_owner'] is True
        assert snapshot['workspace_location'] == 'New York Office'
        assert snapshot['team_capacity'] is not None
        assert len(snapshot['team_capacity']) == 2

        owner_member = next(
            m for m in snapshot['team_capacity'] if m['member_ref'] == '[MEMBER_1]'
        )
        assert owner_member['daily_minutes'] == 480
        assert owner_member['weekly_minutes'] == 2400

        member_member = next(
            m for m in snapshot['team_capacity'] if m['member_ref'] == '[MEMBER_2]'
        )
        assert member_member['daily_minutes'] == 420
        assert member_member['weekly_minutes'] == 2100

    def test_non_owner_snapshot_excludes_location_and_capacity(self):
        actor = self.member
        registry = PrivacyRegistry(self.workspace.id, actor)
        snapshot = build_workspace_snapshot(self.workspace.id, actor, registry)

        assert snapshot['actor_is_owner'] is False
        assert snapshot['workspace_location'] is None
        assert snapshot['team_capacity'] is None

    def test_snapshot_structure_with_location_and_capacity(self):
        actor = self.owner
        registry = PrivacyRegistry(self.workspace.id, actor)
        snapshot = build_workspace_snapshot(self.workspace.id, actor, registry)

        assert 'workspace_location' in snapshot
        assert 'team_capacity' in snapshot

        team_capacity = snapshot['team_capacity']
        assert isinstance(team_capacity, list)
        assert all('member_ref' in m for m in team_capacity)
        assert all('daily_minutes' in m for m in team_capacity)
        assert all('weekly_minutes' in m for m in team_capacity)

    def test_members_include_capacity_in_registry(self):
        actor = self.owner
        registry = PrivacyRegistry(self.workspace.id, actor)

        assert len(registry.members) == 2

        owner_member = next(
            m for m in registry.members if m['ref'] == '[MEMBER_1]'
        )
        assert owner_member['daily_capacity_minutes'] == 480
        assert owner_member['weekly_capacity_minutes'] == 2400

        member_member = next(
            m for m in registry.members if m['ref'] == '[MEMBER_2]'
        )
        assert member_member['daily_capacity_minutes'] == 420
        assert member_member['weekly_capacity_minutes'] == 2100
