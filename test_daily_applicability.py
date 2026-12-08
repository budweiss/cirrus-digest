"""Exercise the real summarizer with synthetic text and no model/network access."""
import ast
from pathlib import Path
import re
import sys
import types
import unittest
from unittest.mock import Mock, patch


class ApplicabilityPrompt(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).with_name('cirrus_daily.py')
        tree = ast.parse(source.read_text())
        function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'summarize_item')
        self.model = Mock(return_value='[LOCAL] A synthetic local tool.\nReferenced: None')
        self.ns = dict(MIN_SUMMARIZABLE_CHARS=120, log=Mock(), bump=Mock(),
                       ollama_summarize=self.model, re=re)
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), 'exec'), self.ns)
        self.item = dict(content='A synthetic tool runs on owned machines. ' * 5,
                         source='Synthetic', subject='Test', published='2026-12-08')

    def summarize(self):
        with patch.dict(sys.modules, {'cirrus_rag': types.SimpleNamespace(build_context=lambda q: '')}):
            return self.ns['summarize_item'](self.item)

    def test_applicability_has_unknown_and_low_relevance_exceptions(self):
        self.assertEqual(self.summarize(), '[LOCAL] A synthetic local tool.')
        prompt = self.model.call_args.args[0]
        for tag in ('[LOCAL]', '[CLOUD]', '[BOTH]', '[UNSPECIFIED]', '[LOW-AI-RELEVANCE]'):
            self.assertIn(tag, prompt)
        self.assertIn('Open-source alone does not establish local usability', prompt)
        self.assertIn('cloud-hosted does not mean enterprise-only', prompt)
        self.assertIn('based only on explicit evidence', prompt)
        self.model.assert_called_once()

    def test_empty_content_does_not_classify_or_call_model(self):
        self.item['content'] = ''
        self.assertIn('NO CONTENT TO SUMMARIZE', self.summarize())
        self.model.assert_not_called()


if __name__ == '__main__':
    unittest.main()
