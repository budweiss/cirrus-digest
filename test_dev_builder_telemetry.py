"""Direct builder telemetry regression; synthetic responses, no network or credentials."""
import ast
from pathlib import Path
import types
import unittest
from unittest.mock import Mock, patch

class BuilderTelemetryTest(unittest.TestCase):
    def run_call(self, reason, ledger_failure=False, http_failure=False):
        tree = ast.parse(Path(__file__).with_name('dev_agent.py').read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'call_claude_build')
        record = Mock(side_effect=RuntimeError('synthetic') if ledger_failure else None)
        response = Mock()
        response.raise_for_status.side_effect = RuntimeError('synthetic HTTP') if http_failure else None
        response.json.return_value = {'stop_reason': reason, 'content': [{'type':'text','text':'synthetic patch'}], 'usage': {'input_tokens':321,'output_tokens':54}}
        post = Mock(return_value=response)
        ns = {'_creds':lambda:{'anthropic_api_key':'synthetic'}, '_builder_model':lambda c:'synthetic-model', 'CLAUDE_API_URL':'https://invalid.test', '_LB':types.SimpleNamespace(record_call=record), 'time':types.SimpleNamespace(perf_counter=Mock(side_effect=[10.0,12.5]))}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), '<builder>', 'exec'), ns)
        with patch.dict('sys.modules', {'requests':types.SimpleNamespace(post=post)}):
            if http_failure:
                with self.assertRaises(RuntimeError): ns['call_claude_build']('system','user')
                record.assert_not_called()
            else:
                self.assertEqual(ns['call_claude_build']('system','user'), 'synthetic patch')
        return record,post

    def test_timing_finish_and_unchanged_request(self):
        for reason,expected in [('end_turn','stop'),('max_tokens','length'),('tool_use','tool_calls'),('unknown',None)]:
            with self.subTest(reason=reason):
                record,post=self.run_call(reason)
                kw=record.call_args.kwargs
                self.assertEqual((kw['wall_seconds'],kw['finish_reason'],kw['in_tok'],kw['out_tok']),(2.5,expected,321,54))
                self.assertNotIn('content',kw)
                self.assertEqual(post.call_args.kwargs['json'],{'model':'synthetic-model','max_tokens':32768,'system':'system','thinking':{'type':'disabled'},'messages':[{'role':'user','content':'user'}]})
                self.assertEqual(post.call_args.kwargs['timeout'],300)
    def test_ledger_failure_does_not_change_answer(self): self.run_call('end_turn',ledger_failure=True)
    def test_http_failure_does_not_invent_usage(self): self.run_call('end_turn',http_failure=True)

if __name__ == '__main__': unittest.main()
