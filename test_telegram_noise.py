"""Regression cases for S718 notification noise and current evidence."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
import server_request_watch as watch
import telewarden as tw
import telewarden_worker as worker

class NoiseTests(unittest.TestCase):
    def test_request_changes_and_uncertain_delivery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); (root/watch.STATE).mkdir(parents=True)
            send = Mock(return_value=True)
            def run(items):
                return watch.notify_changes(root, 'cirrus', {'items': items}, send)
            a = {'id':'a', 'reason':'awaiting_send'}
            b = {'id':'b', 'reason':'prior_review_required'}
            self.assertFalse(run([a,b])); self.assertEqual(send.call_count,1)
            run([a]); run([]); run([b,a]); self.assertEqual(send.call_count,1)
            c = {'id':'a', 'reason':'delivery_uncertain'}
            send.return_value = False
            self.assertTrue(run([c,b])); self.assertEqual(send.call_count,2)
            self.assertTrue(run([b,c])); self.assertEqual(send.call_count,2)
            self.assertTrue(run([]))  # removing a request cannot erase send uncertainty

    def test_legacy_exact_snapshot_and_crash_are_not_replayed(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); folder=root/watch.STATE; folder.mkdir(parents=True)
            items=[{'id':'a','reason':'awaiting_send'}]
            fingerprint=watch.hashlib.sha256(json.dumps(items,sort_keys=True).encode()).hexdigest()
            (folder/'notice.json').write_text(json.dumps({'fingerprint':fingerprint,'state':'accepted_by_health_route'}))
            send=Mock(return_value=True)
            watch.notify_changes(root,'cirrus',{'items':items},send)
            send.assert_not_called()
            items.append({'id':'b','reason':'delivery_uncertain'})
            send.side_effect=RuntimeError('synthetic interrupted send')
            with self.assertRaises(RuntimeError):watch.notify_changes(root,'cirrus',{'items':items},send)
            send.reset_mock()
            self.assertTrue(watch.notify_changes(root,'cirrus',{'items':items},send))
            send.assert_not_called()

    def test_skywarden_clear_and_mixed_findings(self):
        self.assertEqual(tw.sky_items('billsnow: NOT a failure — verified. Job ran clean.'),[])
        self.assertEqual(tw.sky_items('intake: flagged overdue — ACTUALLY HEALTHY: active, not an error.'),[])
        for suffix in ('but 2 blocked_no_worker requests remain.', 'but 2 open tickets remain.',
                       'but another worker failed.', 'but credentials are missing.'):
            self.assertTrue(tw.sky_items('intake: ACTUALLY HEALTHY, '+suffix),suffix)
        self.assertTrue(tw.sky_items('billsnow: NOT a failure, but another job failed.'))
        self.assertTrue(tw.sky_items('intake: 2 open tickets; flagged overdue — ACTUALLY HEALTHY.'))
        self.assertTrue(tw.sky_items('worker: failed; intake flagged overdue — ACTUALLY HEALTHY.'))

    def test_latest_sample_not_first_sample_and_private_stays_empty(self):
        c={'id':'x','status':'new','last':20,'count':1,'days':{},'history':[],
           'sample':'old','title':'old','private':False}
        row={'source':'cirrus','job':'test','t':30}
        tw.touch_case({'x':c},'x',row,'new evidence',31,{},[])
        self.assertEqual(c['sample'],'new evidence')
        row['t']=10;tw.touch_case({'x':c},'x',row,'older evidence',32,{},[])
        self.assertEqual(c['sample'],'new evidence')
        c.update(private=True,sample='');row['t']=40
        tw.touch_case({'x':c},'x',row,'',41,{},[])
        self.assertEqual(c['sample'],'')

    def test_empty_provider_reply_does_not_repair_monitor(self):
        c={'id':'x','job':'model_health','sample':'empty replies: 1 PAID repl(ies) returned NO text -- all max_tokens spent thinking (research:synthesise [anthropic] x1)'}
        self.assertEqual(worker.target(c),'reported-model-route:research:synthesise')
        self.assertFalse(worker.in_scope(c))
        c['sample']='monitor parser failed'
        self.assertEqual(worker.target(c),'model_health')

if __name__=='__main__':unittest.main()
