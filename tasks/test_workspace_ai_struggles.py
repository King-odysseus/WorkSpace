import json
from django.test import TestCase, RequestFactory
from django.contrib.auth.models import User
from rest_framework.test import force_authenticate

from .models import Workspace, WorkspaceSetting, Membership
from .workspace_tools import workspace_ai_chat, _encrypt_secret


class WorkspaceAiStrugglesTest(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.owner = User.objects.create_user(
            username='owner',
            email='owner@example.com',
            password='password123'
        )
        self.workspace = Workspace.objects.create(
            name='Test Business',
            slug='test-business',
            location='Nairobi, Kenya'
        )
        # Create owner membership
        Membership.objects.create(
            workspace=self.workspace,
            user=self.owner,
            role='owner'
        )
        encrypted_key = _encrypt_secret('test-api-key')
        self.setting = WorkspaceSetting.objects.create(
            workspace=self.workspace,
            ai_enabled=True,
            ai_user_ids=[self.owner.id],
            ai_default_provider='openai',
            ai_enabled_providers=['openai'],
            ai_provider_config={
                'openai': {
                    'api_key_encrypted': encrypted_key,
                    'model': 'gpt-4'
                }
            }
        )

    def test_workspace_ai_chat_stores_struggles(self):
        # Create a request with owner as the user
        request = self.factory.post(
            '/api/workspaces/{workspace_id}/ai-chat'.format(workspace_id=self.workspace.id),
            data=json.dumps({
                'message': "I've been struggling with cash flow this quarter. We have too many overdue invoices.",
                'provider': 'openai'
            }),
            content_type='application/json'
        )
        # Add user attribute to request (force_authenticate doesn't do this in all cases)
        request.user = self.owner
        force_authenticate(request, user=self.owner)

        # Mock parse_provider_response to return struggles
        from . import workspace_tools as wt
        original_parse = wt.parse_provider_response

        def mock_parse(content, registry):
            result = original_parse(content, registry)
            # Add struggles to the parsed result
            if isinstance(content, str):
                try:
                    content_dict = json.loads(content)
                except json.JSONDecodeError:
                    content_dict = {}
            else:
                content_dict = content
            result['struggles'] = [
                "Cash flow is tight with many overdue invoices",
                "Monthly expenses exceed income in Q1"
            ]
            return result

        wt.parse_provider_response = mock_parse

        # Mock urlrequest.urlopen to avoid calling real OpenAI API
        original_urlopen = wt.urlrequest.urlopen

        def mock_urlopen(req, *args, **kwargs):
            # Parse the request body to determine provider
            body = json.loads(req.data.decode('utf-8'))
            
            # Check if this is a Claude request
            provider = 'claude' if 'anthropic-version' in req.headers else 'openai'
            
            # Build the response body
            if provider == 'claude':
                response_body = json.dumps({
                    'id': 'chatcmpl-test-123',
                    'type': 'message',
                    'role': 'assistant',
                    'content': [{
                        'type': 'text',
                        'text': json.dumps({
                            'answer': 'I can help you analyze your cash flow struggles.',
                            'actions': None,
                            'struggles': [
                                "Cash flow is tight with many overdue invoices",
                                "Monthly expenses exceed income in Q1"
                            ]
                        })
                    }],
                    'model': body.get('model', 'claude-3-5-haiku-latest'),
                    'stop_reason': 'end_turn',
                    'usage': {
                        'input_tokens': 20,
                        'output_tokens': 40
                    }
                })
            else:
                # OpenAI-compatible response
                response_body = json.dumps({
                    'id': 'chatcmpl-test-123',
                    'object': 'chat.completion',
                    'created': 1700000000,
                    'model': body.get('model', 'gpt-4'),
                    'choices': [{
                        'index': 0,
                        'message': {
                            'role': 'assistant',
                            'content': json.dumps({
                                'answer': 'I can help you analyze your cash flow struggles.',
                                'actions': None,
                                'struggles': [
                                    "Cash flow is tight with many overdue invoices",
                                    "Monthly expenses exceed income in Q1"
                                ]
                            })
                        },
                        'finish_reason': 'stop'
                    }],
                    'usage': {
                        'prompt_tokens': 20,
                        'completion_tokens': 40,
                        'total_tokens': 60
                    }
                })

            # Create a mock response that supports context manager protocol
            class MockResponse:
                def __init__(self, body):
                    self._body = body
                    
                def read(self):
                    return self._body.encode('utf-8')
                    
                def getcode(self):
                    return 200
                    
                def getheaders(self):
                    return [('Content-Type', 'application/json')]
                    
                def __enter__(self):
                    return self
                    
                def __exit__(self, exc_type, exc_val, exc_tb):
                    pass

            return MockResponse(response_body)

        wt.urlrequest.urlopen = mock_urlopen

        try:
            response = workspace_ai_chat(request, self.workspace.id)
            # Print response details for debugging
            print(f"Response status: {response.status_code}")
            print(f"Response content: {response.content.decode()}")
            self.assertEqual(response.status_code, 200)

            # Refresh setting to get updated ai_struggles
            self.setting.refresh_from_db()

            # Verify struggles were stored
            struggles = self.setting.ai_struggles or []
            self.assertIsInstance(struggles, list)
            self.assertEqual(len(struggles), 2)
            self.assertIn("Cash flow is tight with many overdue invoices", struggles)
            self.assertIn("Monthly expenses exceed income in Q1", struggles)

        finally:
            # Restore original parse function
            wt.parse_provider_response = original_parse
            # Restore original urlopen
            wt.urlrequest.urlopen = original_urlopen

    def test_parse_provider_response_with_struggles(self):
        from .ai_actions import parse_provider_response, PrivacyRegistry

        registry = PrivacyRegistry(self.workspace.id, self.owner)

        # Test with struggles in JSON
        content_with_struggles = json.dumps({
            'answer': 'Here is your response',
            'actions': None,
            'struggles': [
                "High staff turnover in sales team",
                "Inventory costs rising by 15% monthly"
            ]
        })

        result = parse_provider_response(content_with_struggles, registry)

        self.assertIn('struggles', result)
        self.assertEqual(len(result['struggles']), 2)
        self.assertIn("High staff turnover in sales team", result['struggles'])
        self.assertIn("Inventory costs rising by 15% monthly", result['struggles'])

    def test_normalize_struggles_handles_various_formats(self):
        from .ai_actions import _normalize_struggles

        # Test with list of strings
        struggles = _normalize_struggles([
            "First struggle",
            "Second struggle"
        ])
        self.assertEqual(len(struggles), 2)

        # Test with list of dicts
        struggles = _normalize_struggles([
            {'text': 'Struggle one'},
            {'title': 'Struggle two'}
        ])
        self.assertEqual(len(struggles), 2)
        self.assertIn('Struggle one', struggles[0])

        # Test with single string
        struggles = _normalize_struggles("Single struggle")
        self.assertEqual(len(struggles), 1)

        # Test with None
        struggles = _normalize_struggles(None)
        self.assertEqual(struggles, [])

        # Test capping at 20
        many_struggles = [f"Struggle {i}" for i in range(25)]
        struggles = _normalize_struggles(many_struggles)
        self.assertEqual(len(struggles), 20)
