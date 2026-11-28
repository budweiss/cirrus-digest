"""S693: explicit Anthropic socket timeout, same contract as S467's kimi_timeout. Offline."""
import unittest
from unittest.mock import patch
import llm_providers as lp

REPLY = {'model': 'claude-sonnet-5', 'stop_reason': 'end_turn', 'usage': {},
         'content': [{'type': 'text', 'text': 'ok'}]}
BASE = {'anthropic_api_key': 'EXAMPLE-only', 'claude_model': 'claude-sonnet-5', 'prompt_cache': False}


class AnthropicTimeoutTests(unittest.TestCase):
    def setUp(self):
        for name in ('_record_usage', '_note_finish'):
            p = patch.object(lp, name); p.start(); self.addCleanup(p.stop)

    def test_explicit_timeout_reaches_transport_and_keeps_request(self):
        with patch.object(lp, '_http_post', return_value=REPLY) as post:
            self.assertEqual(lp._anthropic(dict(BASE, anthropic_timeout=600), 'system', 'user', 14000), 'ok')
            self.assertEqual(post.call_args.kwargs['timeout'], 600)
            body = post.call_args.args[2]
            self.assertEqual((body['max_tokens'], body['system'], body['messages']),
                             (14000, 'system', [{'role': 'user', 'content': 'user'}]))

    def test_default_unchanged(self):
        with patch.object(lp, '_http_post', return_value=REPLY) as post:
            lp._anthropic(dict(BASE), 's', 'u', 10)
            self.assertEqual(post.call_args.kwargs['timeout'], lp._TIMEOUT)

    def test_invalid_timeout_never_calls_provider(self):
        for value in (True, '300', 0, -1, 601, float('nan'), float('inf')):
            with patch.object(lp, '_http_post') as post:
                with self.assertRaises(lp.ProviderError):
                    lp._anthropic(dict(BASE, anthropic_timeout=value), 's', 'u', 10)
                post.assert_not_called()


if __name__ == '__main__':
    unittest.main()
