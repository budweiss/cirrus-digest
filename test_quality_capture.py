import tempfile,unittest,json
from pathlib import Path
from unittest.mock import patch
import quality_capture as C
import request_telemetry as T
from test_verified_calculation import AskIntegration

class CaptureTests(unittest.TestCase):
 def test_private_queue_and_bounds(self):
  with tempfile.TemporaryDirectory() as td:
   b=Path(td);args=('synthetic question','synthetic evidence','synthetic answer','gpt-oss:120b','http://127.0.0.1:11434')
   self.assertEqual(C.capture(*args,base=b,host='cumulus1'),'captured')
   self.assertEqual(C.capture(*args,base=b,host='cumulus1'),'duplicate')
   p=next((b/'queue').glob('*.json'));self.assertEqual(p.stat().st_mode&0o777,0o600)
   self.assertEqual(json.loads(p.read_text())['evidence'],'synthetic evidence')
   self.assertEqual(C.capture('q','x'*13000,'a',*args[3:],base=b,host='cumulus1'),'oversize')
   self.assertEqual(C.capture(*args[:4],'https://outside.invalid',base=b,host='cumulus1'),'unverified_endpoint')
 def test_generator_can_differ_from_reviewer_but_must_match_wire(self):
  with tempfile.TemporaryDirectory() as td:
   args=('q','e','a','other-local-model','http://127.0.0.1:11434')
   self.assertEqual(C.capture(*args,base=Path(td),host='cirrus',expected_model='other-local-model'),'captured')
   self.assertEqual(C.capture(*args,base=Path(td),host='cirrus',expected_model='different'),'unverified_model')
 def test_suppression_and_failure_never_affect_answer(self):
  with patch('quality_capture.capture',side_effect=OSError()),patch.object(T,'emit') as emit:
   T.capture_quality('q','e','a','m','url');self.assertEqual(emit.call_args.args[0]['status'],'unavailable')
   token=T.SUPPRESS.set(True)
   try:T.capture_quality('q','e','a','m','url')
   finally:T.SUPPRESS.reset(token)
   self.assertEqual(emit.call_count,1)

class NormalPath(AskIntegration):
 def test_capture_receives_original_request_source_and_answer(self):
  import types,sys
  rag=types.ModuleType('cirrus_rag');rag.retrieve=lambda *a,**k:[{'date':'2026-12-07','text':'Synthetic source.'}]
  registry=types.ModuleType('registry');registry.CLAUDE_API_KEY=''
  from unittest.mock import Mock
  response=Mock();response.json.return_value={'response':'Synthetic final answer.','model':'gpt-oss:120b'}
  capture=Mock();self.ns['request_telemetry'].capture_quality=capture
  self.ns.update(requests=types.SimpleNamespace(post=Mock(return_value=response)),OLLAMA_HOST='http://127.0.0.1:11434',MODEL='gpt-oss:120b')
  with patch.dict(sys.modules,{'cirrus_rag':rag,'registry':registry}):answer=self.ns['cmd_ask']('Synthetic question?')
  self.assertIn('Synthetic final answer.',answer)
  capture.assert_called_once_with('Synthetic question?','[2026-12-07]: Synthetic source.','Synthetic final answer.','gpt-oss:120b','http://127.0.0.1:11434','gpt-oss:120b')
if __name__=='__main__':unittest.main()
