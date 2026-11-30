import unittest
from unittest.mock import patch, MagicMock

from tasks import workspace_tools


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


class TestWebSearchResults(unittest.TestCase):
    @patch('tasks.workspace_tools.urlrequest.urlopen')
    def test_web_search_results_extract_snippets(self, mock_urlopen):
        """_web_search_results fetches DuckDuckGo HTML and extracts snippets."""
        # Fake DuckDuckGo HTML response
        fake_html = '''<!DOCTYPE html>
<html>
<head><title>Test Results</title></head>
<body>
<div class="result">
    <h2><a href="/link1">First Result</a></h2>
    <div class="snippet">This is the first result snippet about local businesses.</div>
</div>
<div class="result">
    <h2><a href="/link2">Second Result</a></h2>
    <div class="snippet">Another snippet about competitors in the area.</div>
</div>
<div class="result">
    <h2><a href="/link3">Third Result</a></h2>
    <div class="desc">A third result with weather information for the region.</div>
</div>
</body>
</html>'''
        
        mock_response = MagicMock()
        mock_response.read.return_value = fake_html.encode('utf-8')
        mock_response.__enter__ = lambda self: self
        mock_response.__exit__ = MagicMock()
        mock_urlopen.return_value.__enter__.return_value = mock_response
        
        query = 'local restaurants'
        location = 'downtown area'
        
        result = workspace_tools._web_search_results(query, location)
        
        mock_urlopen.assert_called_once()
        call_args = mock_urlopen.call_args[0][0]
        # The URL is encoded, so check for parts of the query
        call_str = str(call_args)
        self.assertIn('local%20restaurants', call_str)
        self.assertIn('downtown%20area', call_str)

        self.assertIn('WEB SEARCH RESULTS', result)
        self.assertIn('local businesses', result)
        self.assertIn('competitors', result)
        self.assertIn('weather', result)

    def test_web_search_results_empty_query(self):
        """_web_search_results returns empty string for empty query."""
        result = workspace_tools._web_search_results('', 'some location')
        self.assertEqual(result, '')

    def test_web_search_results_no_location(self):
        """_web_search_results works without a location."""
        query = 'events this weekend'
        
        with patch('tasks.workspace_tools.urlrequest.urlopen') as mock_urlopen:
            fake_html = '''<!DOCTYPE html>
<html><body>
<div class="result">
    <div class="snippet">Weekend festival in the city center.</div>
</div>
</body></html>'''
            
            mock_response = MagicMock()
            mock_response.read.return_value = fake_html.encode('utf-8')
            mock_response.__enter__ = lambda self: self
            mock_response.__exit__ = MagicMock()
            mock_urlopen.return_value.__enter__.return_value = mock_response
            
            result = workspace_tools._web_search_results(query, None)
            
            self.assertIn('WEB SEARCH RESULTS', result)
            self.assertIn('Weekend festival', result)


if __name__ == '__main__':
    unittest.main()
