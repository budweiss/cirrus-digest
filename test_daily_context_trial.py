import json, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch, Mock
import daily_context_trial as t
import pedagogy_daily as p

class Trial(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);(self.root/'config').mkdir()
        self.cfg={'trial':'s674','enabled':True,'starts_at':time.time()-60,'ends_at':time.time()+86400}
        self.save()
        q=patch.object(t,'resident_allocations',return_value={'available':False});q.start();self.addCleanup(q.stop)
        for target,value in [('daily_context_trial.socket.gethostname','cumulus1'),('daily_context_trial.memory',48)]:
            q=patch(target,return_value=value);q.start();self.addCleanup(q.stop)
    def save(self): (self.root/'config'/t.CONTROL).write_text(json.dumps(self.cfg))
    def select(self,host='http://127.0.0.1:11434',model='gpt-oss:120b'):return t.select(self.root,host,model)
    def good(self,**changes):
        d={'response':'private answer','prompt_eval_count':520,'eval_count':800,'load_duration':1000000,'done_reason':'stop'};d.update(changes);return d
    def test_scope_and_expiry(self):
        self.assertEqual(self.select(),65536)
        for host,model in [('http://remote:11434','gpt-oss:120b'),('http://localhost:8000','gpt-oss:120b'),('http://localhost:11434','other')]:self.assertEqual(self.select(host,model),8192)
        with patch.object(t.socket,'gethostname',return_value='cirrus'):self.assertEqual(self.select(),8192)
        self.cfg['ends_at']=time.time()-1;self.save();self.assertEqual(self.select(),8192)
    def test_rollback_latch_and_low_memory(self):
        with patch.object(t,'memory',return_value=31):self.assertEqual(self.select(),8192)
        self.assertTrue((self.root/'config'/t.STOP).exists());self.assertEqual(self.select(),8192)
    def test_unknown_control_and_memory_do_not_enable(self):
        with patch.object(t,'memory',side_effect=OSError()):self.assertEqual(self.select(),8192)
        (self.root/'config'/t.CONTROL).write_text('{}');self.assertEqual(self.select(),8192)
    def test_good_call_preserved_and_numeric_privacy(self):
        t.record(self.root,65536,self.good(),20,observation={'resident_before':True,'resident_context_before':65536,'private':'secret'})
        raw=(self.root/'out/daily-context-trial.jsonl').read_text();self.assertNotIn('private',raw);self.assertNotIn('secret',raw)
        row=json.loads(raw);self.assertFalse(row['rollback']);self.assertEqual(self.select(),65536)
    def test_each_detectable_regression_stops_subsequent_calls(self):
        cases=[dict(error=True),dict(data=self.good(response='')),dict(data=self.good(done_reason='length')),dict(data=self.good(load_duration=16000000000)),dict(elapsed=36)]
        for changes in cases:
            with self.subTest(changes=list(changes)):
                (self.root/'config'/t.STOP).unlink(missing_ok=True)
                t._STOPPED.discard(str(self.root))
                args={'data':self.good(),'elapsed':20};args.update(changes);t.record(self.root,65536,**args)
                self.assertEqual(self.select(),8192)
    def test_monitor_write_failure_stops(self):
        with patch.object(t.os,'open',side_effect=OSError()):t.record(self.root,65536,self.good(),20)
        self.assertEqual(self.select(),8192)
    def test_inactive_calls_never_write(self):
        t.record(self.root,8192,self.good(),20);self.assertFalse((self.root/'out').exists())
    def retained(self):
        self.cfg.update(mode='retained', retained_from=time.time()-60,
                        starts_at=time.time()-10*86400, ends_at=time.time()-7*86400)
        self.save()
    def test_retained_policy_survives_trial_expiry_with_exact_scope(self):
        self.retained(); self.assertEqual(self.select(),65536)
        with patch.object(t.socket,'gethostname',return_value='cirrus'):
            self.assertEqual(self.select(),8192)
        self.assertEqual(self.select(model='other'),8192)
        self.assertEqual(self.select(host='http://remote:11434'),8192)
        self.cfg['enabled']=False;self.save();self.assertEqual(self.select(),8192)
    def test_retained_metadata_fails_closed(self):
        self.retained()
        for value in [None,True,-1,float('nan'),time.time()+86400]:
            self.cfg['retained_from']=value;self.save();self.assertEqual(self.select(),8192)
        self.cfg.update(mode='unknown',retained_from=time.time()-60)
        self.save();self.assertEqual(self.select(),8192)
    def test_retained_safeguards_still_latch(self):
        cases=[dict(error=True),dict(data=self.good(response='')),
               dict(data=self.good(done_reason='length')),
               dict(data=self.good(load_duration=16000000000)),dict(elapsed=36)]
        for changes in cases:
            with self.subTest(changes=list(changes)),tempfile.TemporaryDirectory() as td:
                root=Path(td);(root/'config').mkdir()
                cfg=dict(self.cfg,mode='retained',retained_from=time.time()-60)
                (root/'config'/t.CONTROL).write_text(json.dumps(cfg))
                args={'data':self.good(),'elapsed':20};args.update(changes)
                t.record(root,65536,**args)
                self.assertEqual(t.select(root,'http://localhost:11434','gpt-oss:120b'),8192)
                self.assertTrue((root/'config'/t.STOP).exists())
    def test_retained_memory_monitor_and_existing_stop(self):
        self.retained()
        with patch.object(t,'memory',return_value=31):self.assertEqual(self.select(),8192)
        self.assertEqual(self.select(),8192)
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);(root/'config').mkdir()
            (root/'config'/t.CONTROL).write_text(json.dumps(self.cfg))
            with patch.object(t.os,'open',side_effect=OSError()):
                self.assertEqual(t.select(root,'http://localhost:11434','gpt-oss:120b'),8192)
            # os.open also prevents writing the stop file; the process latch must hold.
            self.assertIn(str(root),t._STOPPED)
            self.assertEqual(t.select(root,'http://localhost:11434','gpt-oss:120b'),8192)
    def test_real_caller_wire_and_accounting(self):
        response=Mock();response.json.return_value=self.good()
        with patch.object(p.requests,'post',return_value=response) as wire, patch('native_observation.before',return_value={}), patch.object(t,'select',return_value=65536),patch.object(t,'record') as record,patch.object(p,'load_json',return_value={}),patch('llm_budget.record_call') as ledger:
            answer=p.ollama('synthetic',{'digest':{'ollama_model':'gpt-oss:120b'}})
        self.assertEqual(answer,'private answer');self.assertEqual(wire.call_args.kwargs['json']['options'],{'num_ctx':65536})
        self.assertEqual(ledger.call_args.kwargs['num_ctx'],65536);record.assert_called_once()
    def test_actual_caller_error_records_without_retry(self):
        with patch.object(p.requests,'post',side_effect=RuntimeError('private')) as wire,patch('native_observation.before',return_value={}),patch.object(t,'select',return_value=65536),patch.object(t,'record') as record:
            self.assertEqual(p.ollama('synthetic',{}),'[Summarization error: RuntimeError]')
        wire.assert_called_once();self.assertTrue(record.call_args.kwargs['error'])

    def diagnostic(self):
        return json.loads((self.root/'out/daily-context-stops.jsonl').read_text().splitlines()[-1])
    def test_pre_call_diagnostics_and_latch_preserved(self):
        with patch.object(t,'memory',return_value=14.5): self.assertEqual(self.select(),8192)
        row=self.diagnostic();self.assertEqual(row['reason'],'low_memory');self.assertEqual(row['available_gib'],14.5)
        self.assertEqual(row['requested_context'],65536);self.assertEqual(row['effective_context'],8192)
        path=self.root/'config'/t.STOP;before=path.stat().st_mtime_ns
        with patch.object(t,'resident_allocations',side_effect=AssertionError('must not probe')):
            self.assertEqual(self.select(),8192)
        self.assertEqual(path.stat().st_mtime_ns,before)
    def test_unknown_memory_reason_and_logging_failure(self):
        with patch.object(t,'memory',side_effect=OSError('private')):self.assertEqual(self.select(),8192)
        self.assertEqual(self.diagnostic()['reason'],'memory_unknown')
        with patch.object(t,'stop_diagnostic',side_effect=OSError('private')):t.stop(self.root)
        self.assertEqual(self.select(),8192)
    def test_latch_precedes_diagnostic_even_if_disk_fails(self):
        def check(*args):self.assertIn(str(self.root),t._STOPPED)
        with patch.object(Path,'touch',side_effect=OSError()),patch.object(t,'stop_diagnostic',side_effect=check):
            with self.assertRaises(OSError):t.stop(self.root)
        self.assertEqual(self.select(),8192)
    def test_residency_metadata_allowlist_and_no_inference(self):
        response=Mock(status=200);response.read.return_value=json.dumps({'models':[{'name':'private-name','size':12,'size_vram':8,'context_length':4096,'private':'secret'}]}).encode()
        conn=Mock();conn.getresponse.return_value=response
        # Call original implementation despite the fixture's default probe mock.
        import importlib.util
        spec=importlib.util.spec_from_file_location('diagnostic_isolated',t.__file__);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with patch.object(module.http.client,'HTTPConnection',return_value=conn):r=module.resident_allocations()
        conn.request.assert_called_once_with('GET','/api/ps');conn.close.assert_called_once()
        self.assertNotIn('private',json.dumps(r));self.assertNotIn('secret',json.dumps(r));self.assertEqual(r['models'][0]['context_length'],4096)
    def test_residency_failure_is_bounded_and_content_free(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('diagnostic_failure',t.__file__);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        for status,raw in [(500,b'private'),(200,b'x'*65537),(200,b'invalid')]:
            response=Mock(status=status);response.read.return_value=raw
            conn=Mock();conn.getresponse.return_value=response
            with patch.object(module.http.client,'HTTPConnection',return_value=conn) as factory:
                self.assertEqual(module.resident_allocations(),{'available':False})
            factory.assert_called_once_with('127.0.0.1',11434,timeout=1)
            response.read.assert_called_once_with(65537)
        with patch.object(module.http.client,'HTTPConnection') as factory:
            factory.return_value.request.side_effect=TimeoutError('private')
            self.assertEqual(module.resident_allocations(),{'available':False})
    def test_post_call_reason(self):
        t.record(self.root,65536,self.good(done_reason='length'),20)
        self.assertEqual(self.diagnostic()['reason'],'finish_length')

if __name__=='__main__':unittest.main()
