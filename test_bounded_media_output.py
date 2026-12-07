import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import bounded_media_output as b

class Truncated(RuntimeError): pass

class Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.calls=[]
    def run_output(self, finishes):
        def complete(system,source,task,**kw):
            self.calls.append(kw)
            reason=finishes.pop(0)
            if reason=='length':raise Truncated()
            return reason
        return b.generate('instructions','private source','tag',root=self.root,complete=complete,truncated=Truncated,counter=lambda text:100)
    def state(self):return json.loads(next(self.root.rglob('state.json')).read_text())
    def test_quality_packet_remains_private_and_receipt_numeric(self):
        with patch.object(b.socket,'gethostname',return_value='cumulus1'):
            self.run_output(['PRIVATE ANSWER'])
        p=next(self.root.rglob('quality-packet.json'))
        self.assertEqual(p.stat().st_mode & 0o777,0o600)
        self.assertEqual(json.loads(p.read_text())['answer'],'PRIVATE ANSWER')
        self.assertNotIn('PRIVATE ANSWER',next(self.root.rglob('receipt.json')).read_text())

    def test_large_single_then_cached_without_new_calls(self):
        self.assertEqual(self.run_output(['whole']),'whole')
        self.assertEqual(self.calls[0]['output_start'],12288)
        self.assertEqual(self.run_output([]),'whole');self.assertEqual(len(self.calls),1)
    def test_four_sections_shared_budget_and_no_hidden_retries(self):
        result=self.run_output(['length','a','b','c','d'])
        self.assertIn('## Direct answer',result)
        self.assertEqual([c['output_start'] for c in self.calls],[12288,4096,4096,4096,4096])
        self.assertTrue(all(c['attempts']==1 for c in self.calls))
        self.assertEqual(self.state()['reserved_output'],28672)
        self.assertTrue(self.state()['complete'])
    def test_incomplete_section_is_not_accepted_or_budget_reset(self):
        with self.assertRaises(b.IncompleteOutput):self.run_output(['length','ok','length'])
        self.assertFalse(self.state()['complete']);self.assertEqual(self.state()['sections'],['ok'])
        with self.assertRaises(b.IncompleteOutput):self.run_output(['next','last'])
        self.assertEqual(len(self.calls),5);self.assertFalse(self.state()['complete'])
    def test_interrupted_attempt_is_not_replayed(self):
        self.run_output(['ok']);p=next(self.root.rglob('state.json'));s=self.state();s.update(complete=False,pending=True);p.write_text(json.dumps(s))
        with self.assertRaises(b.IncompleteOutput):self.run_output([])
        self.assertEqual(len(self.calls),1)
    def test_deadline_stops_instead_of_retrying(self):
        import time
        with self.assertRaises(b.IncompleteOutput):
            with b.deadline(.01):time.sleep(.1)
    def test_elapsed_budget_is_not_reset(self):
        self.run_output(['ok']);p=next(self.root.rglob('state.json'));s=self.state();s.update(complete=False,seconds=b.MAX_SECONDS);p.write_text(json.dumps(s))
        with self.assertRaises(b.IncompleteOutput):self.run_output([])
        self.assertEqual(len(self.calls),1)
    def test_actual_analysis_uses_larger_output_only_for_prose(self):
        import media_pipeline as m
        import sys, types
        seen=[]
        def request(path,payload):
            if path=='/tokenize':return {'count':100}
            seen.append(payload['max_tokens'])
            return {'model':m.MODEL,'choices':[{'finish_reason':'stop','message':{'content':'finished prose'}}], 'usage':{'prompt_tokens':100,'completion_tokens':20},'_cowork_wall_seconds':2.5}
        budget=types.SimpleNamespace(record_call=lambda *a,**kw:None,response_metrics=lambda *a:{})
        with patch.object(m,'request',request), patch.object(m,'ROOT',self.root), patch.dict(sys.modules,{'knowledge_freshness':types.SimpleNamespace(apply=lambda s,model:s),'llm_budget':budget}):
            result=m.analyze('source','instructions',root=self.root,counter=lambda text:100)
        self.assertEqual(result,'finished prose');self.assertEqual(seen,[12288])
        receipt=json.loads(next(self.root.rglob('receipt.json')).read_text())
        measurement=receipt['call_measurements'][0]
        self.assertEqual((measurement['output_tokens'],measurement['wall_seconds'],measurement['finish_reason']),(20,2.5,'stop'))
        self.assertNotIn('finished prose',json.dumps(receipt))
        calls=[]
        def injected(system,source,task):calls.append(task);return '{"claims": []}'
        self.assertEqual(m.analyze('other source','instructions',claims=True,root=self.root,caller=injected,counter=lambda text:100),[])
        self.assertEqual(len(calls),1)

if __name__=='__main__':unittest.main()
