"""S809: the model is never handed citations it cannot use. Synthetic company, no model, no network."""
import unittest
import stock_research as r


class OldCitations(unittest.TestCase):
    def setUp(self):
        self.previous = {'outlook': 'mixed', 'next_check': 'n', 'paragraphs': [
            {'text': 'first', 'evidence': [{'id': 1, 'quote': 'gone'}, {'id': 7, 'quote': 'kept'}]},
            {'text': 'second', 'evidence': [{'id': 2, 'quote': 'gone too'}]}]}

    def test_only_citations_to_supplied_documents_remain(self):
        out = r.without_old_citations(self.previous, [{'id': 7}, {'id': 8}])
        self.assertEqual([p['evidence'] for p in out['paragraphs']], [[{'id': 7, 'quote': 'kept'}], []])
        self.assertEqual([p['text'] for p in out['paragraphs']], ['first', 'second'])
        self.assertEqual((out['outlook'], out['next_check']), ('mixed', 'n'))

    def test_the_saved_draft_is_not_changed(self):
        r.without_old_citations(self.previous, [])
        self.assertEqual(len(self.previous['paragraphs'][0]['evidence']), 2)

    def test_no_previous_draft(self):
        self.assertIsNone(r.without_old_citations(None, [{'id': 1}]))

    def test_the_prompt_uses_it(self):
        seen = []
        docs = [{'id': 7, 'kind': 'k', 'published': None, 'title': 't', 'text': 'x' * 50}]
        def stop(system, prompt, task):
            seen.append(prompt); raise RuntimeError('stop_here')
        from unittest.mock import patch
        with patch.object(r, 'evidence_ready'), patch.object(r.valuation, 'from_documents', return_value=None), \
                self.assertRaises(RuntimeError):
            r.make_draft({'ticker': 'ZZZ', 'name': 'Synthetic', 'role': 'watch'}, docs, {}, self.previous,
                         '2026-12-22T00:00:00+00:00', caller=stop)
        self.assertIn('kept', seen[0]); self.assertNotIn('gone', seen[0])


if __name__ == '__main__':
    unittest.main()
