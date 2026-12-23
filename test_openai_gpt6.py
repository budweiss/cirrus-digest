"""S809: GPT-6 Luna replaces gpt-4.1 and gpt-4o-mini. OpenAI refuses max_tokens for GPT-5 and GPT-6 models, and
Luna can spend a short limit thinking, so its limit has a floor. Astra and other models keep theirs."""
import unittest
from unittest.mock import patch
import capability_health
import llm_budget
import llm_providers as lp

REPLY = {'model': 'm', 'choices': [{'message': {'content': 'ok'}, 'finish_reason': 'stop'}]}


class OpenAIGpt6(unittest.TestCase):
    def body(self, provider, creds, limit):
        with patch.object(lp, '_http_post', return_value=REPLY) as post:
            lp._PROVIDERS[provider](creds, 's', 'u', limit)
        return post.call_args.args[2]

    def openai(self, model, limit):
        return self.body('openai', {'openai_api_key': 'synthetic', 'openai_model': model}, limit)

    def test_luna_uses_the_new_field_and_the_floor(self):
        body = self.openai('gpt-6-luna', 1200)
        self.assertNotIn('max_tokens', body)
        self.assertEqual((body['max_completion_tokens'], body['reasoning_effort']), (4096, 'low'))
        self.assertEqual(self.openai('gpt-6-luna', 8192)['max_completion_tokens'], 8192)
        self.assertEqual(self.openai('gpt-5.4-nano', 512)['max_completion_tokens'], 4096)

    def test_other_models_keep_the_callers_limit(self):
        self.assertEqual(self.openai('gpt-6-astra', 1200)['max_completion_tokens'], 1200)
        old = self.openai('gpt-4.1', 1200)
        self.assertEqual(old['max_tokens'], 1200)
        self.assertNotIn('max_completion_tokens', old)
        grok = self.body('grok', {'grok_api_key': 'synthetic', 'grok_model': 'gpt-6-luna'}, 1200)
        self.assertEqual(grok['max_tokens'], 1200)

    def test_admission_sees_the_limit_that_is_sent(self):   # llm_routing and capability_dispatch both use this
        creds = {'openai_model': 'gpt-6-luna'}
        self.assertEqual(lp._wire_max_tokens('openai', creds, 1200), 4096)
        self.assertEqual(lp._wire_max_tokens('grok', creds, 1200), 1200)
        self.assertEqual(lp._wire_max_tokens('openai', {}, 1200), 1200)
        self.assertEqual(lp._wire_max_tokens('anthropic', {'anthropic_effort': 'low'}, 200), 4096)
        self.assertEqual(lp._wire_max_tokens('anthropic', {}, 200), 200)

    def test_luna_is_priced_and_has_a_capacity(self):
        # Base rate only: OpenAI charges 2x in and 1.5x out for a prompt over 272,000 tokens, which no caller sends.
        self.assertAlmostEqual(llm_budget.cost_usd('gpt-6-luna', 10**5, 10**4, llm_budget.load_config(
            str(lp.Path(lp.__file__).parent / 'config/llm_pricing.json'))), 0.015)
        row = capability_health.observe_cloud({'openai_model': 'gpt-6-luna', 'openai_api_key': 'synthetic'}, 'openai',
                                              get=lambda *a: {'data': [{'id': 'gpt-6-luna'}]})
        self.assertTrue(row['healthy'])
        self.assertEqual(row['usable_input_tokens'], 922_000)


if __name__ == '__main__':
    unittest.main()
