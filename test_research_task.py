"""Deterministic research decisions; synthetic inputs, no live provider calls."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import research_task as r


class ResearchDecisions(unittest.TestCase):
    def test_plan_validation(self):
        plan = {'subquestions': ['Which platforms are supported?'],
                'success_looks_like': r.PLANNING_SUCCESS}
        self.assertEqual(r._parse_decomposition(json.dumps(plan)), plan)
        self.assertTrue(r._valid_decomposition('```json\n' + json.dumps(plan) + '\n```'))
        for questions in ([], [''], [4], ['q'] * (r.MAX_SUBQ + 1)):
            with self.subTest(questions=questions):
                self.assertFalse(r._valid_decomposition(json.dumps(dict(plan, subquestions=questions))))
        self.assertFalse(r._valid_decomposition(json.dumps(dict(plan, success_looks_like='Assume success'))))
        self.assertFalse(r._valid_decomposition('not JSON'))

    def test_invalid_plan_falls_back_without_retry(self):
        with patch.object(r, '_council', return_value=({}, 'invalid')) as council:
            self.assertEqual(r.decompose('Original question?', ['offline'], {}),
                             (['Original question?'], ''))
            council.assert_called_once()

    def test_planning_settings_do_not_mutate_input(self):
        original = {'kimi_reasoning_effort': 'high'}
        result = r._planning_creds(original)
        self.assertEqual(original, {'kimi_reasoning_effort': 'high'})
        self.assertEqual(result['kimi_reasoning_effort'], 'low')
        self.assertEqual(result['kimi_response_format']['type'], 'json_schema')

    def test_brief_preserves_requirements(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'brief.md'
            p.write_text('# Heading\nChoose a tool.\nFor Linux.\n- offline\n* small\n')
            self.assertEqual(r.parse_brief(p), ('Choose a tool. For Linux.', ['offline', 'small']))

    def test_synthesis_provenance_and_unknowns(self):
        claim = {'text': 'Support is unverified.', 'sources': []}
        data = {'comparison': [{'requirement': 'Offline', 'option': 'Example',
                'status': 'UNCHECKED', 'evidence': [claim]}],
                'recommendation': [claim], 'counterargument': [claim],
                'WHAT I DID NOT CHECK': [claim]}
        rendered = r.render_synthesis(json.dumps(data), 'https://example.org/source')
        self.assertIn('| UNCHECKED |', rendered)
        self.assertIn('UNSOURCED', rendered)
        claim['sources'] = ['https://example.org/source']
        self.assertIn('<https://example.org/source>', r.render_synthesis(json.dumps(data), 'https://example.org/source'))
        with self.assertRaises(ValueError):
            r.render_synthesis(json.dumps(data), 'No sources retrieved')
        with self.assertRaises(ValueError):
            r.render_synthesis('{"comparison": [], "comparison": []}', '')


if __name__ == '__main__':
    unittest.main()
