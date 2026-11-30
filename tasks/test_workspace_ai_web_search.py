import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from tasks import workspace_tools
from tasks.web_search import SearchError, search_query, search_web


class TestNeedsAreaSearch(unittest.TestCase):
    def test_returns_true_for_area_questions(self):
        """_needs_area_search returns True for area-looking phrases."""
        test_cases = [
            'search the web about local restaurants',
            'Please search online for training venues',
            'do a web search on competitors',
            'check the internet for this week\'s weather',
            'look it up online',
            'search for recruitment agencies in Lagos online',
        ]
        
        for message in test_cases:
            with self.subTest(message=message):
                result = workspace_tools._needs_area_search(message)
                self.assertTrue(result, f'Expected True for: {message}')

    def test_returns_false_for_task_updates(self):
        """_needs_area_search returns False for task update messages."""
        test_cases = [
            'Update the project timeline',
            'Review the quarterly report and approve',
            'Schedule a meeting for next Tuesday',
            'Add new team members to the workspace',
            'What events are on the calendar this week?',
            'Move the local partner tasks to next month',
            'Who is tracking our competitors?',
            'Search the tasks for the weather report',
        ]
        
        for message in test_cases:
            with self.subTest(message=message):
                result = workspace_tools._needs_area_search(message)
                self.assertFalse(result, f'Expected False for: {message}')


class TestSearchQuery(unittest.TestCase):
    def test_the_asking_words_and_hidden_details_are_left_out(self):
        self.assertEqual(search_query('openai', 'Please search the web for training venues'), 'training venues')
        self.assertEqual(search_query('openai', 'Do a web search: grants for [MEMBER_1] [PHONE_1]'), 'grants for')

    def test_the_location_narrows_it_when_it_fits(self):
        self.assertEqual(search_query('openai', 'training venues', 'Lagos'), 'training venues Lagos')
        self.assertEqual(search_query('openai', 'venues in lagos', 'Lagos'), 'venues in lagos')
        self.assertEqual(len(search_query('deepseek', 'word ' * 100, 'Lagos')), 128)


class TestProviderSearch(unittest.TestCase):
    def search(self, provider, base, *bodies):
        sent = []
        queue = list(bodies)

        def fake_urlopen(request, timeout=None):
            sent.append((request.full_url, json.loads(request.data.decode()), dict(request.header_items())))
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return io.BytesIO(json.dumps(item).encode())

        with patch('tasks.web_search.urlrequest.urlopen', fake_urlopen):
            return search_web(provider, base, 'sk-test', 'the-model', 'venues'), sent

    def test_deepseek_uses_its_search_address_with_the_chat_key(self):
        results, sent = self.search('deepseek', 'https://api.deepseek.com/v1', {'results': [
            {'title': 'Venue', 'url': 'https://example.com/a', 'summary': 'A  hall'},
            {'title': 'Repeat', 'url': 'https://example.com/a'},
            {'title': 'Bad', 'url': 'javascript:alert(1)'},
        ]})
        self.assertEqual(results, [{'title': 'Venue', 'url': 'https://example.com/a', 'snippet': 'A hall'}])
        self.assertEqual(sent[0][0], 'https://api.deepseek.com/v1/tools/search')
        self.assertEqual(sent[0][2]['Authorization'], 'Bearer sk-test')

    def test_kimi(self):
        results, sent = self.search('kimi', 'https://api.moonshot.cn/v1', {'search_results': [{'title': 'V', 'url': 'https://example.com', 'snippet': 's'}]})
        self.assertEqual(sent[0][0], 'https://api.moonshot.cn/v1/tools/search')
        self.assertEqual(results[0]['title'], 'V')

    def test_claude_reads_citations_and_results(self):
        body = {'content': [
            {'type': 'web_search_tool_result', 'content': [{'type': 'web_search_result', 'title': 'Listed', 'url': 'https://example.com/b'}]},
            {'type': 'text', 'text': 'x', 'citations': [{'title': 'Quoted', 'url': 'https://example.com/c', 'cited_text': 'words'}]},
        ]}
        results, sent = self.search('claude', 'https://api.anthropic.com/v1/messages', body)
        self.assertEqual([item['title'] for item in results], ['Quoted', 'Listed'])
        self.assertEqual(sent[0][0], 'https://api.anthropic.com/v1/messages')
        self.assertEqual(sent[0][1]['model'], 'the-model')

    def test_openai_falls_back_to_the_older_tool_name(self):
        refused = HTTPError('u', 400, 'Bad', {}, io.BytesIO(b''))
        body = {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'Hall A is good', 'annotations': [
            {'type': 'url_citation', 'title': 'Hall A', 'url': 'https://example.com/d', 'start_index': 0, 'end_index': 6},
        ]}]}]}
        results, sent = self.search('openai', 'https://api.openai.com/v1', refused, body)
        self.assertEqual(sent[1][1]['tools'], [{'type': 'web_search_preview'}])
        self.assertEqual(results[0]['snippet'], 'Hall A')

    def test_failures_are_explained(self):
        for code, words in ((401, 'rejected the saved key'), (402, 'not enough credit'), (404, 'does not offer'), (500, 'answered 500')):
            with self.assertRaisesRegex(SearchError, words):
                self.search('deepseek', 'https://api.deepseek.com', HTTPError('u', code, 'x', {}, io.BytesIO(b'')))
        with self.assertRaisesRegex(SearchError, 'usable answer'):
            self.search('deepseek', 'https://api.deepseek.com', URLError('down'))


if __name__ == '__main__':
    unittest.main()
