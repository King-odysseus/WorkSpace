import json

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Membership, Workspace


class WorkspaceLocationApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='location-owner@example.com', email='location-owner@example.com', password='secure-pass-123')
        self.manager = User.objects.create_user(username='location-manager@example.com', email='location-manager@example.com', password='secure-pass-123')
        self.member = User.objects.create_user(username='location-member@example.com', email='location-member@example.com', password='secure-pass-123')
        self.workspace = Workspace.objects.create(name='Location Test', slug='location-test')
        Membership.objects.create(workspace=self.workspace, user=self.owner, role='owner')
        Membership.objects.create(workspace=self.workspace, user=self.manager, role='manager')
        Membership.objects.create(workspace=self.workspace, user=self.member, role='member')

    def test_owner_can_read_location(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse('workspace-location', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['workspace']['id'], self.workspace.id)
        self.assertIsNone(data['workspace']['location'])

    def test_owner_can_update_location(self):
        self.client.force_login(self.owner)
        payload = json.dumps({'location': 'New York, NY'})
        response = self.client.post(reverse('workspace-location', args=[self.workspace.id]), data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['workspace']['id'], self.workspace.id)
        self.assertEqual(data['workspace']['location'], 'New York, NY')
        self.workspace.refresh_from_db()
        self.assertEqual(self.workspace.location, 'New York, NY')

    def test_owner_can_update_location_with_whitespace(self):
        self.client.force_login(self.owner)
        payload = json.dumps({'location': '   San Francisco, CA   '})
        response = self.client.post(reverse('workspace-location', args=[self.workspace.id]), data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['workspace']['location'], 'San Francisco, CA')

    def test_owner_cannot_submit_empty_location(self):
        self.client.force_login(self.owner)
        payload = json.dumps({'location': '   '})
        response = self.client.post(reverse('workspace-location', args=[self.workspace.id]), data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn('Location is required', data['error'])

    def test_owner_cannot_submit_location_over_120_characters(self):
        self.client.force_login(self.owner)
        long_location = 'x' * 121
        payload = json.dumps({'location': long_location})
        response = self.client.post(reverse('workspace-location', args=[self.workspace.id]), data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn('Location must be 120 characters or fewer', data['error'])

    def test_manager_cannot_read_location(self):
        self.client.force_login(self.manager)
        response = self.client.get(reverse('workspace-location', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 403)
        data = response.json()
        self.assertIn('Only the workspace owner', data['error'])

    def test_manager_cannot_update_location(self):
        self.client.force_login(self.manager)
        payload = json.dumps({'location': 'Chicago, IL'})
        response = self.client.post(reverse('workspace-location', args=[self.workspace.id]), data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 403)
        data = response.json()
        self.assertIn('Only the workspace owner', data['error'])

    def test_member_cannot_read_location(self):
        self.client.force_login(self.member)
        response = self.client.get(reverse('workspace-location', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 403)
        data = response.json()
        self.assertIn('Only the workspace owner', data['error'])

    def test_member_cannot_update_location(self):
        self.client.force_login(self.member)
        payload = json.dumps({'location': 'Boston, MA'})
        response = self.client.post(reverse('workspace-location', args=[self.workspace.id]), data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 403)
        data = response.json()
        self.assertIn('Only the workspace owner', data['error'])

    def test_location_appears_in_owner_auth_me(self):
        self.workspace.location = 'Seattle, WA'
        self.workspace.save(update_fields=['location'])
        self.client.force_login(self.owner)
        response = self.client.get(reverse('auth-me'))
        data = response.json()
        owner_workspace = next(w for w in data['user']['workspaces'] if w['id'] == self.workspace.id)
        self.assertEqual(owner_workspace['location'], 'Seattle, WA')

    def test_location_does_not_appear_in_manager_auth_me(self):
        self.workspace.location = 'Denver, CO'
        self.workspace.save(update_fields=['location'])
        manager_membership = Membership.objects.get(workspace=self.workspace, user=self.manager)
        manager_membership.role = 'manager'
        manager_membership.save()
        self.client.force_login(self.manager)
        response = self.client.get(reverse('auth-me'))
        data = response.json()
        manager_workspace = next(w for w in data['user']['workspaces'] if w['id'] == self.workspace.id)
        self.assertNotIn('location', manager_workspace)

    def test_location_does_not_appear_in_member_auth_me(self):
        self.workspace.location = 'Phoenix, AZ'
        self.workspace.save(update_fields=['location'])
        member_membership = Membership.objects.get(workspace=self.workspace, user=self.member)
        member_membership.role = 'member'
        member_membership.save()
        self.client.force_login(self.member)
        response = self.client.get(reverse('auth-me'))
        data = response.json()
        member_workspace = next(w for w in data['user']['workspaces'] if w['id'] == self.workspace.id)
        self.assertNotIn('location', member_workspace)

    def test_anonymous_user_cannot_access_location(self):
        response = self.client.get(reverse('workspace-location', args=[self.workspace.id]))
        self.assertEqual(response.status_code, 401)

    def test_workspace_location_requires_authentication(self):
        response = self.client.post(reverse('workspace-location', args=[self.workspace.id]), data='{}', content_type='application/json')
        self.assertEqual(response.status_code, 401)

    def test_workspace_location_validates_json_body(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse('workspace-location', args=[self.workspace.id]), data='not json', content_type='application/json')
        self.assertEqual(response.status_code, 400)
        data = response.json()
        self.assertIn('Request body must be valid JSON', data['error'])
