import json,tempfile,unittest
from pathlib import Path
from capability_registry import load_project, local_endpoint_creds

class Registry(unittest.TestCase):
    def test_migration_and_removal_do_not_resurrect_legacy(self):
        with tempfile.TemporaryDirectory() as d:
            legacy=Path(d)/'old.json';shared=Path(d)/'model_capabilities.json'
            self.assertIsNone(load_project('task',legacy))
            legacy.write_text(json.dumps({'enabled':True}))
            self.assertEqual(load_project('task',legacy),{'enabled':True})
            shared.write_text(json.dumps({'version':1,'projects':{'task':{'enabled':False}}}))
            self.assertEqual(load_project('task',legacy),{'enabled':False})
            shared.write_text(json.dumps({'version':1,'projects':{}}))
            self.assertIsNone(load_project('task',legacy))

    def test_bad_shared_registry_never_falls_back(self):
        with tempfile.TemporaryDirectory() as d:
            legacy=Path(d)/'old.json';shared=Path(d)/'model_capabilities.json'
            legacy.write_text('{"enabled":true}')
            for value in [[],{}, {'version':2,'projects':{}}, {'version':1,'projects':{'task':[]}}]:
                shared.write_text(json.dumps(value))
                with self.assertRaises(ValueError):load_project('task',legacy)

    def test_s710_local_endpoint_creds(self):
        self.assertEqual(local_endpoint_creds({}),{})
        good={'url':'http://192.168.100.11:8000','model':'qwen3.8-27b-fp8','timeout':1500}
        self.assertEqual(local_endpoint_creds({'local_endpoints':{'vllm':good}}),
                         {'vllm_url':good['url'],'vllm_model':good['model'],'vllm_timeout':1500})
        bad=[[],{'ollama':good},{'anthropic':good},{'vllm':dict(good,extra=1)},{'vllm':{'url':good['url']}},
             {'vllm':dict(good,url='https://x:1')},{'vllm':dict(good,url='http://x:1/v1')},
             {'vllm':dict(good,url='http://x:1?a=b')},{'vllm':dict(good,model=' ')},
             {'vllm':dict(good,timeout=0)},{'vllm':dict(good,timeout=3601)},{'vllm':dict(good,timeout='9')}]
        for value in bad:
            with self.assertRaises(ValueError):local_endpoint_creds({'local_endpoints':value})

if __name__=='__main__':unittest.main()
