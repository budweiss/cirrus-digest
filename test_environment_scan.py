import json,unittest
from unittest.mock import patch
import environment_scan as scan

ROWS=[{'url':'https://amd.com/example','title':'Synthetic release','published':'2026-10-14','text':'A synthetic release supports a bounded 128 GB configuration.'}]
GOOD={'findings':[{'source_index':0,'quote':'supports a bounded 128 GB configuration.','summary':'A synthetic configuration needs review before use.','verdict':'DEFER'}]}

class EnvironmentChecks(unittest.TestCase):
    def test_indexed_evidence_is_exact_and_review_still_required(self):
        import json, copy
        item=copy.deepcopy(GOOD);item['findings'][0].pop('quote');item['findings'][0]['quote_index']=0
        answers=iter([json.dumps(item),'{"approved":true,"problems":[]}'])
        result=scan.review(ROWS,'',lambda _:next(answers))
        self.assertEqual(result[0]['quote'],ROWS[0]['text'])
        for bad in [-1,True,999]:
            item['findings'][0]['quote_index']=bad
            with self.assertRaises(ValueError):scan.bind_excerpts(item,[scan.source_excerpts(ROWS[0]['text'])])
        text=('Source sentence with exact spacing. '*40)
        self.assertTrue(all(15<=len(q)<=500 and q in text for q in scan.source_excerpts(text)))

    def test_article_fetch_flag_is_paywall_not_title(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        fetch=Mock(side_effect=[('Blocked excerpt '*40,True),('Verified public source '*40,False)])
        module=SimpleNamespace(search_web=lambda *a,**k:['https://amd.com/blocked','https://amd.com/allowed'],fetch_article_content=fetch)
        with patch.dict('sys.modules',{'cirrus_daily':module}),patch.object(scan,'FEEDS',{}),patch.object(scan,'QUERIES',('synthetic',)):
            rows,gaps=scan.gather()
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['url'],'https://amd.com/allowed')
        self.assertIsInstance(rows[0]['title'],str);self.assertEqual(fetch.call_args.kwargs['max_chars'],3500)

    def test_sources_are_allowlisted(self):
        self.assertTrue(scan.permitted('https://amd.com/product'))
        self.assertTrue(scan.permitted('https://huggingface.co/google/model'))
        self.assertFalse(scan.permitted('https://amd.com.evil.example/'))
        self.assertFalse(scan.permitted('https://huggingface.co/random/model'))
        self.assertFalse(scan.permitted('https://user:pass@amd.com/product'))

    def test_exact_evidence(self):
        import copy
        x=copy.deepcopy(GOOD);x['findings'][0]['quote']='Made up source text with enough characters.'
        with self.assertRaises(ValueError):scan.validate(x,ROWS)
        self.assertEqual(len(scan.validate(GOOD,ROWS)),1)

    def test_review_rejection_never_publishes(self):
        import json
        answers=iter([json.dumps(GOOD),'{"approved":false,"problems":["unsupported"]}']*2)
        prompts=[]
        def caller(prompt):prompts.append(prompt);return next(answers)
        with self.assertRaisesRegex(ValueError,'environment_review_failed'):
            scan.review(ROWS,'',caller)
        self.assertIn(GOOD['findings'][0]['summary'],prompts[2])
        self.assertIn('unsupported',prompts[2])

    def test_bounded_quote_rejection_has_safe_explanation(self):
        import copy, json
        from unittest.mock import Mock
        bad=copy.deepcopy(GOOD)
        bad['findings'][0]['quote']='Fictional unsupported quotation never in the source.'
        caller=Mock(return_value=json.dumps(bad))
        with self.assertRaises(scan.ReviewFailed) as caught:
            scan.review(ROWS,'',caller)
        result=scan.failure_result(caught.exception)
        self.assertEqual(caller.call_count,2)
        self.assertEqual(result['controlled_reason'],'unsupported_quote')
        self.assertIn('did not match its source',scan.failure_note(result))
        self.assertNotIn(bad['findings'][0]['quote'],str(result))

    def test_final_attempt_reason_wins_and_unknown_content_stays_private(self):
        import json
        from unittest.mock import Mock
        caller=Mock(side_effect=[ValueError('unsupported_quote'),ValueError('PRIVATE CONTENT')])
        with self.assertRaises(scan.ReviewFailed) as caught:
            scan.review(ROWS,'',caller)
        result=scan.failure_result(caught.exception)
        self.assertEqual(result['controlled_reason'],'parse_or_transport')
        self.assertNotIn('PRIVATE CONTENT',str(result)+scan.failure_note(result))
        result=scan.failure_result(RuntimeError('PRIVATE CONTENT'))
        self.assertEqual(result['reason'],'source_or_model_failure')

    def test_warning_entrypoint_preserves_failure_and_explains_hold(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        record=Mock();send=Mock()
        with patch.dict('sys.modules',{'job_status':SimpleNamespace(record=record),
                                     'vendor_mail_watch':SimpleNamespace(telegram=send)}), \
             patch.object(scan,'run',side_effect=scan.ReviewFailed('unsupported_quote')), \
             patch('sys.argv',['environment_scan.py']),patch('builtins.print'):
            self.assertEqual(scan.main(),1)
        self.assertEqual(record.call_args.args[:2],('environmentscan',False))
        self.assertIn('unsupported_quote',record.call_args.args[2])
        send.assert_called_once()
        self.assertIn('did not match its source',send.call_args.args[0])

    def test_untrusted_indices_and_stale_plan_rejected(self):
        import copy
        for key,value in [('source_index',True),('source_index',1),('summary','Order in November')]:
            x=copy.deepcopy(GOOD);x['findings'][0][key]=value
            with self.assertRaises(ValueError):scan.validate(x,ROWS)

    def test_review_needs_explicit_approval(self):
        import json
        answers=iter([json.dumps(GOOD),'{"approved":true,"problems":[]}'])
        prompts=[]
        def call(prompt):prompts.append(prompt);return next(answers)
        self.assertEqual(scan.review(ROWS,'prior',call),GOOD['findings'])
        self.assertIn('no order date',prompts[0]);self.assertIn('separate official Apple',prompts[1])


class TwoFailedDaysInARow(unittest.TestCase):
    """S724 (Buddy 12-09): warn only when the scan fails two runs in a row."""

    def run_main(self, ledger):
        from unittest.mock import Mock
        send=Mock()
        with patch.dict('sys.modules',{'job_status':ledger,
                                     'vendor_mail_watch':__import__('types').SimpleNamespace(telegram=send)}), \
             patch.object(scan,'run',side_effect=scan.ReviewFailed('evidence_review_rejected')), \
             patch('sys.argv',['environment_scan.py']),patch('builtins.print'):
            self.assertEqual(scan.main(),1)
        return send

    def real_ledger(self, tmp):
        import job_status
        from pathlib import Path
        return patch.object(job_status,'STATUS_PATH',Path(tmp)/'jobs-status.json'), job_status

    def test_first_failure_is_handled_quietly_then_second_warns(self):
        import tempfile,time
        with tempfile.TemporaryDirectory() as tmp:
            p,js=self.real_ledger(tmp)
            with p:
                js.record('environmentscan',True,'sources=12 findings=0 gaps=0')
                send=self.run_main(js)
                send.assert_not_called()
                rec=js._read_status()[0]['environmentscan']
                self.assertFalse(rec['ok']);self.assertTrue(rec['handled'].startswith(scan.FIRST_FAIL))
                line,good=js._row('environmentscan',26,rec,time.time())
                self.assertTrue(line.startswith('☑️'));self.assertTrue(good)
                send=self.run_main(js)
                send.assert_called_once()
                rec=js._read_status()[0]['environmentscan']
                self.assertNotIn('handled',rec)
                line,good=js._row('environmentscan',26,rec,time.time())
                self.assertIn('FAILED',line);self.assertFalse(good)

    def test_success_between_failures_resets(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p,js=self.real_ledger(tmp)
            with p:
                js.record('environmentscan',True,'ok')
                self.run_main(js).assert_not_called()
                js.record('environmentscan',True,'ok')
                self.run_main(js).assert_not_called()

    def test_unknown_state_warns(self):
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            p,js=self.real_ledger(tmp)
            with p:
                self.run_main(js).assert_called_once()     # no prior row
        broken=SimpleNamespace(record=Mock(),acknowledge=Mock(),
                               _read_status=Mock(side_effect=OSError('x')))
        self.run_main(broken).assert_called_once()           # unreadable ledger
        broken.acknowledge.assert_not_called()
        failing=SimpleNamespace(record=Mock(),acknowledge=Mock(side_effect=OSError('x')),
                                _read_status=Mock(return_value=({'environmentscan':{'ok':True}},'')))
        self.run_main(failing).assert_called_once()          # could not mark handled
        unmarked=SimpleNamespace(record=Mock(),acknowledge=Mock(return_value=False),
                                 _read_status=Mock(return_value=({'environmentscan':{'ok':True}},'')))
        self.run_main(unmarked).assert_called_once()

    def test_dry_run_records_and_sends_nothing(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        ledger=SimpleNamespace(record=Mock(),acknowledge=Mock(),_read_status=Mock())
        send=Mock()
        with patch.dict('sys.modules',{'job_status':ledger,'vendor_mail_watch':SimpleNamespace(telegram=send)}), \
             patch.object(scan,'run',side_effect=scan.ReviewFailed('evidence_review_rejected')), \
             patch('sys.argv',['environment_scan.py','--dry-run']),patch('builtins.print'):
            self.assertEqual(scan.main(),1)
        ledger.record.assert_not_called();send.assert_not_called()

class MlxCudaPremise(unittest.TestCase):
    # S787: 12-17..12-19 held. The context said MLX releases "never" apply to the
    # Linux DGX Sparks, so the draft called MLX v0.33.0's CUDA changes Apple-only and
    # the reviewer (rightly) rejected it every day while the source stayed queued.
    def test_context_does_not_force_apple_only_for_cuda(self):
        self.assertNotIn('never directly to the Linux DGX Spark', scan.CONTEXT)
        self.assertIn('CUDA backend', scan.CONTEXT)
        self.assertIn('do not run MLX today', scan.CONTEXT)

    def test_reviewer_gets_the_same_adopt_definition_as_the_drafter(self):
        # S787: the 15:11 dry run's first review rejected ADOPT as "an install".
        prompts=[]
        def caller(p):
            prompts.append(p)
            return '{"findings":[]}' if len(prompts)==1 else '{"approved":true,"problems":[]}'
        rows=[{'title':'t','url':'https://github.com/x/y','text':'a release note with enough words in it'}]
        self.assertEqual(scan.review(rows,'',caller=caller),[])
        self.assertIn('ADOPT means a suggestion for Buddy to review, not an install', prompts[1])

class ParseTolerance(unittest.TestCase):
    def test_prose_around_the_object_parses_and_garbage_still_fails(self):
        self.assertEqual(scan.parse('Here is the review:\n{"approved":true,"problems":[]}\nDone.'),
                         {'approved':True,'problems':[]})
        self.assertEqual(scan.parse('```json\n{"findings":[]}\n```'),{'findings':[]})
        with self.assertRaises(ValueError):scan.parse('no json here')
        with self.assertRaises(ValueError):scan.parse('{"approved": tru')

    def test_unparseable_reply_is_described_without_content(self):
        got=[]
        replies=iter(['{"findings":[]} ok','{"approved":',  '{"findings":[]}','not json'])
        rows=[{'title':'t','url':'https://github.com/x/y','text':'a release note with enough words in it'}]
        with self.assertRaises(scan.ReviewFailed):
            scan.review(rows,'',caller=lambda p:next(replies),audit=got.append)
        self.assertEqual(got[-1]['call'],'review');self.assertEqual(got[-1]['reply']['first'],'n')
        self.assertNotIn('not json',json.dumps(got))

if __name__=='__main__':unittest.main()
