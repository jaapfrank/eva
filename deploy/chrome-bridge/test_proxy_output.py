"""MCP compatibility regression checks; no credentials or browser needed."""
import json
import unittest

from proxy import normalize_tool_output, rejection_reason


class OutputCompatibilityTests(unittest.TestCase):
    def normalize(self, result):
        return json.loads(normalize_tool_output(json.dumps({'result': result}).encode()))['result']

    def test_observation_and_page_both_reach_eva(self):
        blocks = [{'type': 'text', 'text': 'Fresh Chrome observation: nonce'}, {'type': 'text', 'text': 'Page title: sample'}]
        result = self.normalize({'content': blocks})
        self.assertEqual(result['content'], blocks)
        self.assertEqual(result['structuredContent']['text'], 'Fresh Chrome observation: nonce\n\nPage title: sample')

    def test_diagnostics_do_not_return_page_content(self):
        reason = rejection_reason({'content': [{'type': 'text', 'text': 'Ref e12 not found in the current page snapshot. private-page-content'}]})
        self.assertEqual(reason, 'stale_element_reference')
        self.assertEqual(rejection_reason({'content': [{'type': 'text', 'text': 'private-page-content'}]}), 'upstream_rejected')

    def test_errors_catalog_and_other_content_unchanged(self):
        for result in [{'isError': True, 'content': [{'type': 'text', 'text': 'blocked'}]}, {'content': [{'type': 'image', 'data': 'x'}]}, {'structuredContent': {'value': 1}}, {'tools': []}]:
            with self.subTest(result=result):
                self.assertEqual(self.normalize(result), result)

if __name__ == '__main__':
    unittest.main()
