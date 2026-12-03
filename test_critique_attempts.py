import ast
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import model_attempt_tracking


def functions(filename, names, ns):
    tree = ast.parse(Path(__file__).with_name(filename).read_text())
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    exec(compile(ast.Module(body=nodes, type_ignores=[]), filename, 'exec'), ns)


class Tests(unittest.TestCase):
    def test_critique_status_and_notice(self):
        for reason, reply, state in [('length','private text','incomplete'),('stop','ok','complete'),(None,'text','unverified'),('stop','','empty')]:
            provider = types.SimpleNamespace(call=Mock(return_value=reply), last_finish_reason=lambda:reason)
            ns={'llm_providers':provider,'_SYSTEM':'s'}
            functions('opportunity_scout.py', ['_ask','cross_examine','critique_notice'], ns)
            result=ns['cross_examine']([('local',{'key':'a'},'proposal')],{})[0]
            self.assertEqual(result['critique'],reply)
            self.assertEqual(result['critique_status'],state)
            self.assertEqual(provider.call.call_args.kwargs['max_tokens'],1200)
            self.assertEqual(bool(ns['critique_notice'](state)),state!='complete')
        provider.call.side_effect=RuntimeError('fixture')
        status={'state':'complete'}
        self.assertEqual(ns['_ask']('local','q',{},status=status),'')
        self.assertEqual(status['state'],'failed')

    def run_media(self, reasons, count=1, transport=False):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        caps=[];sleeps=[];usage=[]
        def request(path,payload):
            caps.append(payload['max_tokens'])
            if transport:raise RuntimeError('transport')
            reason=reasons[len(caps)-1]
            return {'model':'m','choices':[{'finish_reason':reason,'message':{'content':'private answer'}}], 'usage':{'prompt_tokens':7,'completion_tokens':9}}
        ns={'math':__import__('math'),'OutputTruncated':type('OutputTruncated',(RuntimeError,),{}),'ROOT':Path(temp.name),'MODEL':'m','MAX_OUTPUT_TOKENS':8192,'token_count':lambda x:count,'request':request,'time':types.SimpleNamespace(sleep=sleeps.append)}
        functions('media_pipeline.py',['complete'],ns)
        budget=types.SimpleNamespace(record_call=lambda *a,**kw:usage.append(kw),response_metrics=lambda *a:{})
        with patch.dict(sys.modules,{'knowledge_freshness':types.SimpleNamespace(apply=lambda s,m:s),'llm_budget':budget}):
            if transport or reasons[-1]!='stop':
                with self.assertRaises(RuntimeError):ns['complete']('private prompt','private text','private tag')
            else:self.assertEqual(ns['complete']('private prompt','private text','private tag'),'private answer')
        raw=(Path(temp.name)/'out/media-attempts.jsonl').read_text()
        self.assertNotIn('private',raw)
        return caps,sleeps,[json.loads(l) for l in raw.splitlines()],usage

    def test_recovered_request_preserves_caps_and_sleep(self):
        caps,sleeps,rows,usage=self.run_media(['length','length','stop'])
        self.assertEqual(caps,[2048,4096,8192]);self.assertEqual(sleeps,[10,20])
        self.assertEqual(len(usage),3);self.assertEqual(len({r['request_id'] for r in rows}),1)
        self.assertEqual(rows[-1]['outcome'],'accepted');self.assertEqual(rows[-1]['attempt'],3)
    def test_exhausted_and_transport(self):
        caps,_,rows,_=self.run_media(['length']*3)
        self.assertEqual(len(caps),3);self.assertEqual(rows[-1]['outcome'],'exhausted')
        caps,_,rows,usage=self.run_media([],transport=True)
        self.assertEqual(len(caps),1);self.assertEqual(rows[-1]['outcome'],'error');self.assertEqual(usage,[])
    def test_context_ceiling(self):
        self.assertEqual(self.run_media(['length','stop'],30400)[0],[2048,2112])
    def test_writer_failure_nonfatal(self):
        with patch('model_attempt_tracking.os.open',side_effect=OSError):
            self.assertFalse(model_attempt_tracking.record('/invalid', 'a'*32,'attempt_start',1))

if __name__=='__main__':unittest.main()
