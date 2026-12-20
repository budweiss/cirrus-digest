import copy
import json
import tempfile
import unittest
from datetime import datetime,timezone
from unittest.mock import patch
import stock_schedule as S

QUOTE='Synthetic revenue for the period ended 2026-09-30 was 100 units.'
EV={'companies':[{'ticker':'EXAMPLE','recorded_at':datetime.now(timezone.utc).isoformat(),
    'documents':[{'id':1,'text':QUOTE,'url':'https://example.com/filing','published':'2026-10-01'}]}]}
CHECKS={k:'Missing synthetic source evidence; no conclusion established.' for k in S.research_checks.HEADINGS}
DEC={'research_checks':dict(CHECKS),'decisions':[{'ticker':'EXAMPLE','action':'HOLD','reason':'Await supported valuation.',
    'valuation':'No verified valuation available.','counterargument':'Business evidence may deteriorate.',
    'exit_trigger':'Review a verified adverse business event.','evidence':[{'id':1,'quote':QUOTE}]}],
    'explanation':'No trades while valuation evidence remains incomplete; the primary filing remains context.'}

class ScheduleChecks(unittest.TestCase):
    def test_empty_research_cannot_report_a_passed_selection(self):
        caller=unittest.mock.Mock()
        with self.assertRaisesRegex(ValueError,'^no_accepted_research$'):
            S.choose({'companies':[]},{},{},'2026-10-14','pm',caller=caller)
        caller.assert_not_called()

    def test_empty_research_failure_alerts_even_when_report_was_delivered(self):
        value={'status':'sent','decision_review':'failed_no_accepted_research','job':'pm','date':'2026-10-29'}
        with tempfile.TemporaryDirectory() as td:
            result,record,notice=self._dispatch_pm(td,value)
        self.assertNotIn('held_once',result)
        record.assert_called_once_with('pm',False,'status=sent decision_review=failed_no_accepted_research')
        self.assertIn('needs attention',notice.call_args[0][0])

    def test_daily_collects_research_before_quoting_all_accepted_candidates(self):
        from pathlib import Path
        events=[]
        def researched(slot):
            events.append('research')
            return copy.deepcopy(EV)
        def quoted(slot, candidate_symbols=(), reconcile=False):
            self.assertFalse(reconcile)
            events.append('quotes')
            self.assertEqual(candidate_symbols, ['EXAMPLE'])
            raise RuntimeError('synthetic_stop_before_decisions')
        with tempfile.TemporaryDirectory() as td, patch.object(S,'HOME',Path(td)), \
             patch.object(S.paper,'market_session',return_value={'reason':'regular_session'}), \
             patch.object(S,'feedback',return_value={}),patch.object(S,'refresh_research',side_effect=researched), \
             patch.object(S,'public_followup',return_value={}),patch.object(S,'newsletter_evidence',return_value={}), \
             patch.object(S,'snapshot',side_effect=quoted):
            with self.assertRaisesRegex(RuntimeError,'synthetic_stop_before_decisions'):
                S.daily('pm',False,'2026-10-14',Path(td))
        self.assertEqual(events,['research','quotes'])

    def test_scorecard_quotes_original_fields_without_inventing_dates_or_causes(self):
        row={'ticker':'EXAMPLE','action':'HOLD','decided_at':'2026-10-01T12:00:00Z',
             'reason':'Recorded expectation only: an unverified catalyst.',
             'scheduled_review':'2026-10-22','observed_on':'2026-11-14',
             'observed_late':True,'price_return_percent':'123.45',
             'evidence':[{'quote':'private original source excluded from narrative'}]}
        data={'due_21_28_day_reviews':[row],'prior_fixed_reviews':[]}
        before=copy.deepcopy(data);text=S.scorecard_recorded_text(data)
        quoted=json.loads(text.split('Due observations (recorded fields):\n\n')[1])
        self.assertEqual(quoted,[{k:v for k,v in row.items() if k not in ('price_return_percent','evidence')}])
        self.assertEqual(data,before)
        self.assertNotIn('123.45',text);self.assertNotIn('private original source',text)
        self.assertIn('not new business findings',text)

    def test_scorecard_preserves_review_gate_and_never_retries_identical_draft(self):
        from contextlib import nullcontext
        for passed in (False,True):
            with self.subTest(passed=passed),patch.object(S.media,'lease',return_value=nullcontext()), \
                    patch.object(S.media,'complete') as generate, \
                    patch.object(S.research,'structured_review',return_value=json.dumps(
                        {'passed':passed,'issues':[] if passed else ['Unsupported fixture claim.']})) as reviewer:
                audit=unittest.mock.Mock()
                if passed:
                    self.assertEqual(S.checked_prose('system',{},'stock-scorecard',audit),S.scorecard_recorded_text({}))
                else:
                    with self.assertRaisesRegex(ValueError,'weekly_review_failed'):
                        S.checked_prose('system',{},'stock-scorecard',audit)
                generate.assert_not_called();self.assertEqual(reviewer.call_count,1)
                self.assertEqual(audit.call_args.args[0]['passed'],passed)

    def test_scorecard_rejection_keeps_failure_summary_on_its_single_attempt(self):
        from pathlib import Path
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as td,patch.object(S.media,'lease',return_value=nullcontext()), \
                patch.object(S.research,'structured_review',return_value=json.dumps(
                    {'passed':False,'issues':['Unsupported fixture claim.']})):
            folder=Path(td)
            with self.assertRaisesRegex(ValueError,'weekly_review_failed'):
                S.checked_prose('system',{},'stock-scorecard',S.prose_audit(folder,'checks.json','stockscorecard'))
            self.assertTrue((folder/'prose-failure-summary.json').exists())
            self.assertFalse(json.loads((folder/'checks.json').read_text())['passed'])

    def test_decision_waits_for_busy_worker_but_has_a_deadline(self):
        import json
        from pathlib import Path
        evidence=copy.deepcopy(EV)
        evidence['companies'][0]['draft']={'paragraphs':[{'evidence':[{'id':1,'quote':QUOTE}]}]}
        for elapsed, succeeds in ((90,True),(301,False)):
            with self.subTest(elapsed=elapsed),tempfile.TemporaryDirectory() as td, \
                 patch.object(S,'ROOT',Path(td)),patch.object(S,'policy',return_value='Synthetic policy'), \
                 patch.object(S.media.time,'monotonic',side_effect=[0,elapsed]), \
                 patch.object(S.media.time,'sleep'), \
                 patch.object(S.media.fcntl,'flock',side_effect=[BlockingIOError(),None]), \
                 patch.object(S.media,'token_count',return_value=100), \
                 patch.object(S.research,'structured_review',return_value='{"passed":false,"issues":["unsupported"]}') as reviewer:
                caller=unittest.mock.Mock(return_value=json.dumps(DEC))
                with self.assertRaisesRegex(ValueError if succeeds else RuntimeError,
                                            'paper_decision_review_failed' if succeeds else 'media_worker_busy'):
                    S.choose(evidence,{}, {},'2026-10-14','am',caller=caller)
                self.assertEqual(caller.call_count,2 if succeeds else 0)
                self.assertEqual(reviewer.call_count,2 if succeeds else 0)

    @staticmethod
    def _newsletter_public():
        rows=[{'id':'exc-%d'%i,'source':'Pub%d'%(i%2),'text':'x'*100} for i in range(1,5)]
        stats={'scanned':6,'eligible':6,'window_days':7,'excluded':{},'selected':4,'deferred':2,'context_chars':400,
               'sources':{'Pub0':{'eligible':3,'offered':2},'Pub1':{'eligible':3,'offered':2}}}
        return {'sources':[],'gaps':[],'newsletter_excerpts':rows,'newsletter_coverage':stats}

    def test_decision_context_defers_trailing_newsletters_until_it_fits(self):
        # S663: 11-16 to 11-19 the request outgrew the 32K worker and no decision ran.
        import json
        public=self._newsletter_public();context={'research':'fixed','public_source_followup':public}
        limit=32768-S.DECISION_OUTPUT_RESERVE-S.DECISION_HEADROOM
        count=lambda text:limit-1000+1000*text.count('"exc-')
        self.assertEqual(S.fit_decision_context('system',context,public,count),['exc-4','exc-3','exc-2'])
        self.assertEqual([r['id'] for r in context['public_source_followup']['newsletter_excerpts']],['exc-1'])
        self.assertLessEqual(count('system\n'+json.dumps(context))+S.DECISION_OUTPUT_RESERVE+S.DECISION_HEADROOM,32768)
        stats=public['newsletter_coverage']
        self.assertEqual((stats['selected'],stats['deferred'],stats['context_chars']),(1,5,100))
        self.assertEqual((stats['sources']['Pub0']['offered'],stats['sources']['Pub1']['offered']),(0,1))
        self.assertIn('1 excerpts offered to the local decision model; 5 deferred',S.source_list({'companies':[]},public))
        fits=self._newsletter_public()
        self.assertEqual(S.fit_decision_context('system',{'p':fits},fits,lambda text:100),[])
        self.assertEqual(len(fits['newsletter_excerpts']),4)
        # Primary research alone over budget: every excerpt goes, then the existing budget error stands.
        over=self._newsletter_public()
        self.assertEqual(len(S.fit_decision_context('system',{'p':over},over,lambda text:40000)),4)
        self.assertEqual(S.fit_decision_context('system',{},{},lambda text:40000),[])

    def test_decision_model_never_sees_a_deferred_excerpt(self):
        import json
        from pathlib import Path
        evidence=copy.deepcopy(EV)
        evidence['companies'][0]['draft']={'paragraphs':[{'evidence':[{'id':1,'quote':QUOTE}]}]}
        public=self._newsletter_public();limit=32768-S.DECISION_OUTPUT_RESERVE-S.DECISION_HEADROOM;checks=[]
        with tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)),patch.object(S,'policy',return_value='Synthetic policy'), \
             patch.object(S.media,'token_count',side_effect=lambda text:limit-2000+1000*text.count('"exc-')), \
             patch.object(S.research,'structured_review',return_value='{"passed":true,"issues":[]}') as reviewer:
            caller=unittest.mock.Mock(return_value=json.dumps(DEC))
            S.choose(evidence,{},{},'2026-10-14','am',caller=caller,audit=checks.append,public=public)
        sent=caller.call_args[0][1]
        self.assertIn('exc-1',sent);self.assertIn('exc-2',sent);self.assertNotIn('exc-3',sent);self.assertNotIn('exc-4',sent)
        self.assertNotIn('exc-3',reviewer.call_args[0][1])
        self.assertEqual(checks[0],{'stage':'context','newsletters_deferred':2})

    def test_retry_reports_the_newsletters_the_decision_saw(self):
        import json
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);public=self._newsletter_public()
            audit=[{'id':r['id'],'disposition':'offered_to_model'} for r in public['newsletter_excerpts']]+[{'id':'other','disposition':'stale'}]
            (folder/'newsletter-evidence.json').write_text(json.dumps(dict(copy.deepcopy(public),audit=audit)))
            limit=32768-S.DECISION_OUTPUT_RESERVE-S.DECISION_HEADROOM
            S.fit_decision_context('system',{'p':public},public,lambda text:limit-1000+1000*text.count('"exc-'))
            S.record_offered(folder,public)
            saved=json.loads((folder/'newsletter-evidence.json').read_text())
            self.assertEqual([r['id'] for r in saved['newsletter_excerpts']],['exc-1'])
            self.assertEqual(saved['newsletter_coverage']['selected'],1)
            self.assertEqual([a['disposition'] for a in saved['audit']],
                             ['offered_to_model','deferred_context_budget','deferred_context_budget','deferred_context_budget','stale'])
            (folder/'request.json').write_text('{}')
            retry=S.newsletter_evidence({'companies':[]},folder)
            self.assertEqual([r['id'] for r in retry['newsletter_excerpts']],['exc-1'])
            self.assertNotIn('audit',retry)

    def test_sent_retry_preserves_failed_or_missing_review_without_side_effects(self):
        import json
        from pathlib import Path
        for review in ('failed_media_worker_busy','passed',None):
            with self.subTest(review=review),tempfile.TemporaryDirectory() as td:
                home=Path(td);(home/'delivery').mkdir()
                (home/'delivery/2026-10-14-am.json').write_text('{"status":"sent"}')
                if review:(home/'request.json').write_text(json.dumps({'decision_review':review}))
                with patch.object(S,'HOME',home),patch.object(S,'snapshot') as snapshot, \
                     patch.object(S,'refresh_research') as research,patch.object(S.sender,'send_verified_once') as send:
                    result=S.daily('am',True,'2026-10-14',home)
                self.assertEqual(result['decision_review'],review or 'failed_missing_review_receipt')
                self.assertEqual(result['status'],'already_sent')
                snapshot.assert_not_called();research.assert_not_called();send.assert_not_called()

    def test_dispatch_keeps_sent_receipt_and_failed_review_separate(self):
        import json
        from pathlib import Path
        from types import SimpleNamespace
        value={'status':'sent','decision_review':'failed_media_worker_busy','job':'am'}
        with tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)), \
             patch.object(S.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout=json.dumps(value))), \
             patch.object(S,'record_status') as record,patch('vendor_mail_watch.telegram',return_value=True):
            result=S.dispatch('am',live=True)
        self.assertEqual(result['status'],'sent')
        self.assertEqual(result['decision_review'],'failed_media_worker_busy')
        record.assert_called_once_with('am',False,'status=sent decision_review=failed_media_worker_busy')

    def _dispatch_pm(self,td,value,prior=None):
        import json
        from pathlib import Path
        from types import SimpleNamespace
        with patch.object(S,'ROOT',Path(td)), \
             patch.object(S.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout=json.dumps(value))), \
             patch.object(S,'record_status') as record,patch('vendor_mail_watch.telegram',return_value=True) as notice:
            if prior:
                root=Path(td)/'private/stock-schedule';root.mkdir(parents=True);(root/'pm-live.json').write_text(json.dumps(prior))
            result=S.dispatch('pm',live=True)
        return result,record,notice

    def test_one_review_hold_on_a_delivered_report_is_not_an_alert(self):
        value={'status':'sent','decision_review':'failed_paper_decision_review_failed','job':'pm','date':'2026-10-29'}
        with tempfile.TemporaryDirectory() as td:
            result,record,notice=self._dispatch_pm(td,value,{'date':'2026-10-28','decision_review':'passed'})
        self.assertTrue(result['held_once'])
        record.assert_called_once_with('pm',True,'status=sent decision_review=failed_paper_decision_review_failed')
        self.assertIn('held',notice.call_args[0][0])

    def test_s679_withheld_research_checks_reach_the_ledger_note(self):
        value={'status':'sent','decision_review':'passed','research_checks':'withheld','job':'pm','date':'2026-11-24'}
        import json
        from pathlib import Path
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)), \
             patch.object(S.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(value))), \
             patch.object(S,'record_status') as record,patch('vendor_mail_watch.telegram',return_value=True):
            S.dispatch('pm',live=True)
        record.assert_called_once_with('pm',True,'status=sent decision_review=passed research_checks=withheld')

    def test_a_second_review_hold_in_a_row_alerts(self):
        value={'status':'sent','decision_review':'failed_paper_decision_review_failed','job':'pm','date':'2026-10-29'}
        with tempfile.TemporaryDirectory() as td:
            result,record,notice=self._dispatch_pm(td,value,{'date':'2026-10-28','decision_review':'failed_paper_decision_review_failed'})
        self.assertNotIn('held_once',result)
        record.assert_called_once_with('pm',False,'status=sent decision_review=failed_paper_decision_review_failed')

    def test_failed_run_records_its_error_not_a_review_placeholder(self):
        with tempfile.TemporaryDirectory() as td:
            _,record,_=self._dispatch_pm(td,{'status':'failed','job':'pm','error_type':'source_adoption_review_failed'})
        record.assert_called_once_with('pm',False,'status=failed error=source_adoption_review_failed')

    def test_smtp_refusal_code_reaches_the_ledger_note(self):
        # S663: the CIRRUS ledger said only "SMTPDataError"; the numeric reply now shows.
        with tempfile.TemporaryDirectory() as td:
            _,record,_=self._dispatch_pm(td,{'status':'failed','job':'pm','error_type':'SMTPDataError','smtp_code':552})
        record.assert_called_once_with('pm',False,'status=failed error=SMTPDataError smtp_code=552')
        import smtplib
        with patch('sys.argv',['stock_schedule.py','--job','am','--live']), \
             patch.object(S,'run',side_effect=smtplib.SMTPDataError(552,b'5.7.0 PRIVATE')), \
             patch('builtins.print') as shown:
            S.main()
        result=json.loads(shown.call_args[0][0])
        self.assertEqual((result['error_type'],result['smtp_code']),('SMTPDataError',552))
        self.assertNotIn('PRIVATE',shown.call_args[0][0])

    def test_every_scheduled_job_records_its_own_monitor_key(self):
        with patch('job_status.record') as record:
            for job in S.JOBS:
                S.record_status(job,False,'Synthetic failure')
                record.assert_called_with('stock'+job,False,'Synthetic failure')
            self.assertEqual(record.call_count,4)
            with self.assertRaisesRegex(ValueError,'unknown_stock_status_job'):
                S.record_status('unapproved',True,'Synthetic result')
            self.assertEqual(record.call_count,4)

    def test_secondary_newsletters_exclude_other_mail_and_preserve_date_limits(self):
        from pathlib import Path
        from datetime import date
        footer='\nThis email was sent to you because you signed up to receive %s. If you no longer wish to receive these emails, click here.'
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            (folder/'20261014-sa.md').write_text('> From: `alerts@email.seekingalpha.com`\nSynthetic secondary opinion only.'+footer%'Wall Street Breakfast')
            (folder/'20261014-other.md').write_text('> From: `person@example.com`\nUnrelated private fixture.'+footer%'Wall Street Breakfast')
            (folder/'20261001-old.md').write_text('> From: `alerts@seekingalpha.com`\nOld fixture.'+footer%'Wall Street Breakfast')
            rows=S.secondary_newsletters(folder,date(2026,10,14))
            empty=S.newsletter_archive(folder,date(2026,10,20))
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['archive_date'],'2026-10-14')
        self.assertIn('not an article publication date',rows[0]['notice'])
        self.assertEqual(empty,{'sa_mail':0,'excluded':0})
        self.assertIn('WARNING: no Seeking Alpha mail',S.source_list(EV,{'newsletter_archive':empty}))

    def test_secondary_newsletters_keep_personal_sa_mail_out_of_the_paper_account(self):
        from pathlib import Path
        from datetime import date
        footer='\nThis email was sent to you because you opted in to receive %s. If you no longer wish to receive these alerts, click here.'
        personal={'ticker':'Synthetic alert.'+footer%'Real-Time Alerts for the EXMPL',
                  'digest':'Synthetic digest.'+footer%'Pre-Market Portfolio Digest',
                  'marker':'Synthetic news on the stocks you follow.'+footer%'Breaking News Alert',
                  'unidentified':'Synthetic mail without a subscription footer.'}
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            for name,body in personal.items():
                (folder/('20261014-%s.md'%name)).write_text('> From: `account@seekingalpha.com`\n'+body)
            self.assertEqual(S.secondary_newsletters(folder,date(2026,10,14)),[])
            (folder/'20261014-general.md').write_text('> From: `account@seekingalpha.com`\nSynthetic macro note.'+footer%'Macro View Daily')
            rows=S.secondary_newsletters(folder,date(2026,10,14))
            archive=S.newsletter_archive(folder,date(2026,10,14))
        self.assertEqual(len(rows),1);self.assertIn('Synthetic macro note',rows[0]['text'])
        self.assertEqual(archive,{'sa_mail':5,'excluded':4})
        listing=S.source_list(EV,{'newsletter_excerpts':rows,'newsletter_archive':archive})
        self.assertIn('5 SA emails archived in the last four days; 4 personal or unidentified excluded',listing)
        self.assertNotIn('WARNING',listing)

    def test_secondary_contribution_requires_both_offered_sources(self):
        public={'newsletter_excerpts':[{'id':'fixture','archive_date':'2026-10-14'}]}
        self.assertIn('contributed no',S.secondary_usage([],public,EV))
        with self.assertRaisesRegex(ValueError,'offered_primary_source'):
            S.secondary_usage([{'secondary_id':'fixture','primary_id':999}],public,EV)
        result=S.secondary_usage([{'secondary_id':'fixture','primary_id':1}],public,EV)
        self.assertIn('2026-10-01',result);self.assertIn('not a verified article date',result)
        listing=S.source_list(EV,public)
        self.assertIn('Primary sources',listing);self.assertIn('Secondary sources',listing)
        self.assertIn('full articles were not fetched',listing)

    def test_model_schema_limits_symbols_to_reviewed_companies(self):
        import json
        response={'model':S.media.MODEL,'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'decisions':[],'explanation':'Synthetic missing evidence means no action is justified.'})}}]}
        with patch.object(S.media,'token_count',return_value=100),patch.object(S.media,'request',return_value=response) as request,patch('llm_budget.record_call'):
            S.decision_complete('Synthetic policy','Synthetic evidence','am',EV['companies'])
        schema=request.call_args.args[1]['response_format']['json_schema']['schema']
        fields=schema['properties']['decisions']['items']['properties']
        self.assertEqual(fields['ticker']['enum'],['EXAMPLE']);self.assertEqual(fields['action']['enum'],['HOLD'])
        self.assertEqual(fields['evidence']['items']['properties']['excerpt']['enum'],['none'])
        drafted=copy.deepcopy(EV['companies']);drafted[0]['draft']={'paragraphs':[{'evidence':[{'id':1,'quote':QUOTE}]}]}
        with patch.object(S.media,'token_count',return_value=100),patch.object(S.media,'request',return_value=response) as request,patch('llm_budget.record_call'):
            S.decision_complete('Synthetic policy','Synthetic evidence','pm',drafted)
        fields=request.call_args.args[1]['response_format']['json_schema']['schema']['properties']['decisions']['items']['properties']
        self.assertEqual(fields['evidence']['items'],{'type':'object','additionalProperties':False,'required':['excerpt'],
                                                     'properties':{'excerpt':{'type':'string','enum':['E1']}}})

    def test_decision_cites_an_excerpt_key_and_code_copies_the_exact_text(self):
        # S663: 11-20 pm the model spliced exact excerpts in every attempt; keys cannot be misquoted.
        import json
        from pathlib import Path
        other='Synthetic second company reported 7 units of backlog at period end.'
        evidence=copy.deepcopy(EV)
        evidence['companies'][0]['documents'][0]['text']='Preamble. '+QUOTE+' Unrelated full-filing text.'
        evidence['companies'][0]['draft']={'paragraphs':[{'evidence':[{'id':1,'quote':QUOTE},{'id':1,'quote':QUOTE},{'id':1,'quote':'too short'}]}]}
        evidence['companies'].append({'ticker':'OTHER','recorded_at':evidence['companies'][0]['recorded_at'],
            'documents':[{'id':2,'text':other,'url':'https://example.com/other','published':'2026-10-02'}],
            'draft':{'paragraphs':[{'evidence':[{'id':2,'quote':other}]}]}})
        self.assertEqual(S.decision_excerpts(evidence['companies']),{'E1':('EXAMPLE',1,QUOTE),'E2':('OTHER',2,other)})
        for key,want in (('E1',None),('E2','decision_excerpt_unknown'),('E9','decision_excerpt_unknown')):
            with self.subTest(key=key),tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)), \
                 patch.object(S,'policy',return_value='Synthetic policy'),patch.object(S.media,'token_count',return_value=100), \
                 patch.object(S.research,'structured_review',return_value='{"passed":true,"issues":[]}') as reviewer:
                dec=copy.deepcopy(DEC);dec['decisions'][0]['evidence']=[{'excerpt':key}];checks=[]
                caller=unittest.mock.Mock(return_value=json.dumps(dec))
                if want:
                    with self.assertRaisesRegex(ValueError,'paper_decision_review_failed'):
                        S.choose(evidence,{},{},'2026-10-14','am',caller=caller,audit=checks.append)
                    self.assertEqual({c.get('reason') for c in checks},{want});self.assertEqual(reviewer.call_count,0)
                    continue
                request,_=S.choose(evidence,{},{},'2026-10-14','am',caller=caller,audit=checks.append)
                self.assertEqual(request['decisions'][0]['evidence'][0]['claim'],QUOTE)
                sent=json.loads(caller.call_args[0][1])
                doc=sent['research']['companies'][0]['documents'][0]
                self.assertEqual(doc['excerpts'],[{'key':'E1','text':QUOTE}]);self.assertNotIn('text',doc)
                self.assertIn(QUOTE,reviewer.call_args[0][1])

    def test_accepted_primary_quote_beyond_article_opening_is_preserved(self):
        import json
        from pathlib import Path
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as td:
            report=Path(td)/'report.md';report.write_text('Synthetic research')
            conn=MagicMock()
            conn.execute.side_effect=[SimpleCursor({'id':1,'started':'2026-10-14T12:00:00Z','finished':'2026-10-14T12:01:00Z','status':'partial','report':str(report)}),
                [{'ticker':'EXAMPLE','recorded_at':'2026-10-14T12:01:00Z','draft':json.dumps({'paragraphs':[{'evidence':[{'id':1,'quote':QUOTE}]}]})}],
                SimpleCursor({'data':json.dumps({'company':{},'documents':[{'id':1,'text':'x'*8000+QUOTE,'url':'https://example.com/filing','published':'2026-10-01'}]})})]
            with patch.object(S.research,'database',return_value=conn):out=S.packet()
            self.assertIn(QUOTE,out['companies'][0]['documents'][0]['text'])

    def test_failed_review_is_a_failed_process_even_when_preview_was_composed(self):
        import io,contextlib
        with patch.object(S.sys,'argv',['stock_schedule.py','--job','am']),patch.object(S,'run',return_value={'status':'preview','decision_review':'failed_paper_decision_review_failed'}),contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(S.main(),1)

    def test_rejected_source_adoption_keeps_the_rejected_decisions(self):
        # S497 P4(a): only the verdict was saved; the decisions it judged were lost.
        import json
        from pathlib import Path
        trials=[{'status':'fetched','published':'2026-10-20','text':'Synthetic public source text.'}]
        decision={'trial':0,'decision':'REJECT','reason':'An index page with no original dated content.','quote':''}
        with tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)), \
             patch.object(S.media,'complete',return_value=json.dumps({'decisions':[decision]})), \
             patch.object(S.research,'structured_review',return_value='{"passed":false,"issues":["Reason overstates coverage."]}'):
            folder=Path(td)/'run';folder.mkdir()
            S.adopt_sources(trials,['need'],folder)
            saved=json.loads((folder/'adoption-rejected.json').read_text())
            self.assertEqual(saved['decisions'],[decision])
            self.assertEqual(saved['review'],{'passed':False,'issues':['Reason overstates coverage.']})
            self.assertEqual(oct((folder/'adoption-rejected.json').stat().st_mode)[-3:],'600')

    def test_http_success_without_dated_original_content_cannot_be_adopted(self):
        trials=[{'status':'fetched','text':QUOTE,'published':None}]
        choice={'trial':0,'decision':'ADOPT','reason':'Synthetic useful original article for a research question.','quote':QUOTE}
        row=S.validate_adoptions({'decisions':[choice]},trials)[0]
        self.assertEqual((row['decision'],row['quote']),('KEEP TRIALING',''))
        self.assertIn('Not adopted',row['reason'])

    def test_rejected_review_adopts_nothing_and_the_report_continues(self):
        import json
        from pathlib import Path
        trials=[{'status':'fetched','published':'2026-10-20','text':QUOTE}]
        decision={'trial':0,'decision':'ADOPT','reason':'Synthetic useful original article for a research question.','quote':QUOTE}
        with tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)), \
             patch.object(S.media,'complete',return_value=json.dumps({'decisions':[decision]})), \
             patch.object(S.research,'structured_review',return_value='{"passed":false,"issues":["Overstates coverage."]}'):
            folder=Path(td)/'run';folder.mkdir()
            choices=S.adopt_sources(trials,['need'],folder)
        self.assertEqual([x['decision'] for x in choices],['KEEP TRIALING'])

    def test_rejected_review_withholds_reasons_but_keeps_them_for_diagnosis(self):
        # S554: a reason the source-decision review disputed sank the report's own
        # review when it was offered as reviewed. It stays in adoption-rejected.json.
        import json
        from pathlib import Path
        trials=[{'status':'fetched','published':None,'text':QUOTE}]
        decision={'trial':0,'decision':'KEEP TRIALING','reason':'Synthetic reason the reviewer disputed for a date.','quote':''}
        with tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)), \
             patch.object(S.media,'complete',return_value=json.dumps({'decisions':[decision]})), \
             patch.object(S.research,'structured_review',return_value='{"passed":false,"issues":["Reason states a date."]}'):
            folder=Path(td)/'run';folder.mkdir()
            choices=S.adopt_sources(trials,['need'],folder)
            kept=json.loads((folder/'adoption-rejected.json').read_text())
        self.assertEqual(choices[0]['reason'],S.WITHHELD_REASON)
        self.assertEqual(choices[0]['decision'],'KEEP TRIALING')
        self.assertEqual(kept['decisions'][0]['reason'],decision['reason'])
        self.assertEqual(S.validate_adoptions({'decisions':choices},trials)[0]['reason'],S.WITHHELD_REASON)

    def test_failed_review_applies_no_disputed_decision(self):
        # S735: a disputed REJECT kept beside a reason saying the trial "keeps its
        # recorded status" read as a contradiction, the final finding of the failed
        # 11-22, 11-29 and 12-13 reports. Every trial now stays on trial, consistently.
        import json
        from pathlib import Path
        trials=[{'trial':0,'status':'fetched','published':None,'text':QUOTE},{'trial':1,'status':'failed','failure':'http_429'}]
        proposed=[{'trial':0,'decision':'KEEP TRIALING','reason':'Synthetic reason the reviewer disputed for a date.','quote':''},
                  {'trial':1,'decision':'REJECT','reason':'Synthetic reason for a page that never loaded.','quote':''}]
        with tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)), \
             patch.object(S.media,'complete',return_value=json.dumps({'decisions':proposed})), \
             patch.object(S.research,'structured_review',return_value='{"passed":false,"issues":["Reason states a date."]}'):
            folder=Path(td)/'run';folder.mkdir()
            choices=S.adopt_sources(trials,['need'],folder)
            kept=json.loads((folder/'adoption-rejected.json').read_text())
        self.assertEqual([(c['decision'],c['reason'],c['quote']) for c in choices],[('KEEP TRIALING',S.WITHHELD_REASON,'')]*2)
        self.assertEqual([d['decision'] for d in kept['decisions']],['KEEP TRIALING','REJECT'])
        # A trial's status field is its fetch result; the reason must not borrow the word.
        self.assertNotIn('status',S.WITHHELD_REASON.lower())
        self.assertEqual(S.validate_adoptions({'decisions':choices},trials),choices)

    def test_passed_review_keeps_reasons(self):
        import json
        from pathlib import Path
        trials=[{'status':'fetched','published':None,'text':QUOTE}]
        decision={'trial':0,'decision':'REJECT','reason':'Synthetic reason the reviewer accepted as fine.','quote':''}
        with tempfile.TemporaryDirectory() as td,patch.object(S,'ROOT',Path(td)), \
             patch.object(S.media,'complete',return_value=json.dumps({'decisions':[decision]})), \
             patch.object(S.research,'structured_review',return_value='{"passed":true,"issues":[]}'):
            folder=Path(td)/'run';folder.mkdir()
            self.assertEqual(S.adopt_sources(trials,['need'],folder)[0]['reason'],decision['reason'])

    def _discovery_preview(self,td,prose):
        # The real discovery() with synthetic pages: two URLs reach one body.
        import json,sqlite3,sys
        from pathlib import Path
        from types import ModuleType,SimpleNamespace
        home=Path(td)/'home';(home/'research').mkdir(parents=True);folder=Path(td)/'run';folder.mkdir()
        (home/'research/universe.json').write_text('{}')
        def database(_):
            conn=sqlite3.connect(':memory:');conn.row_factory=sqlite3.Row
            conn.execute('CREATE TABLE source_candidates(url TEXT,status TEXT,discovered_at TEXT)')
            for i,name in enumerate(('a','b','c')):
                conn.execute('INSERT INTO source_candidates VALUES(?,?,?)',('https://example.com/'+name,'candidate',str(i)))
            return conn
        bodies={'https://example.com/a':b'same page','https://example.com/b':b'same page','https://example.com/c':b'other page'}
        daily=ModuleType('cirrus_daily');daily.search_web=lambda *a,**k:[]
        def adopt(trials,questions,_):
            self.assertEqual(questions,[{'company':'Example Co','question':'Synthetic open question?'}])
            return [{'trial':i,'decision':'REJECT','reason':'Synthetic reason | with a pipe.','quote':''} for i in range(len(trials))]
        with patch.dict(sys.modules,{'cirrus_daily':daily}),patch.object(S,'HOME',home), \
             patch.object(S.research,'validate_manifest',return_value={'companies':[{'name':'Example Co','ticker':'EXAMPLE','hosts':['example.com']}]}), \
             patch.object(S.research,'database',side_effect=database), \
             patch.object(S.research,'latest_review',return_value={'draft':json.dumps({'next_check':'Synthetic open question?'})}), \
             patch.object(S.research,'fetch',side_effect=lambda url,_:(bodies[url],'text/html')), \
             patch.object(S.research,'Page',return_value=SimpleNamespace(title='Synthetic title',text=QUOTE*20,published=None)), \
             patch.object(S,'adopt_sources',side_effect=adopt),patch.object(S,'checked_prose',side_effect=prose) as checked:
            result=S.discovery(False,'2026-11-08',folder)
        return folder,result,checked.call_args[0][1],json.loads((folder/'preview-trials.json').read_text())

    def test_discovery_prose_evidence_has_numbered_trials_and_no_question_list(self):
        # S554: with the question list in the evidence the reviewer rejected a true
        # one-line draft. The list still reaches the adoption step and the saved record.
        with tempfile.TemporaryDirectory() as td:
            _,result,data,saved=self._discovery_preview(td,lambda *a,**k:'Synthetic commentary.')
        self.assertNotIn('unanswered_questions',data)
        self.assertEqual([t['trial'] for t in data['trials']],[0,1,2])
        self.assertEqual(saved['unanswered_questions'],[{'company':'Example Co','question':'Synthetic open question?'}])
        self.assertEqual((result['trials'],result['fetched']),(3,2))

    def test_discovery_counts_one_page_reached_by_two_urls_once(self):
        with tempfile.TemporaryDirectory() as td:
            folder,_,data,_=self._discovery_preview(td,lambda *a,**k:'Synthetic commentary.')
            self.assertEqual(len(list(folder.glob('source-*.txt'))),2)
        self.assertEqual([t.get('failure') for t in data['trials']],[None,'duplicate_of_earlier_trial',None])

    def test_discovery_report_prints_the_trial_record_from_the_data(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            folder,_,_,_=self._discovery_preview(td,lambda *a,**k:'Synthetic commentary.')
            report=(folder/'preview.md').read_text()
        self.assertIn('Synthetic commentary.\n\n## Trial record',report)
        self.assertIn('| 1 | failed: duplicate_of_earlier_trial | no title https://example.com/b | not extracted | none | REJECT | Synthetic reason with a pipe. |',report)
        self.assertIn('- Example Co: Synthetic open question?',report)
        self.assertIn('not assess whether a source answers',report)

    def test_failed_discovery_prose_writes_no_report(self):
        def prose(*a,**k):raise ValueError('weekly_review_failed')
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(ValueError,'weekly_review_failed'):
                self._discovery_preview(td,prose)
            from pathlib import Path
            self.assertFalse((Path(td)/'run/preview.md').exists())
            # S735: the evidence the failed review judged is kept (trials.json is not).
            evidence=json.loads((Path(td)/'run/prose-evidence.json').read_text())
            self.assertEqual([t['trial'] for t in evidence['trials']],[0,1,2])
            self.assertEqual(oct((Path(td)/'run/prose-evidence.json').stat().st_mode)[-3:],'600')
            self.assertFalse((Path(td)/'run/preview-trials.json').exists())

    def test_adopted_source_is_read_by_daily_followup(self):
        from pathlib import Path
        from types import SimpleNamespace
        trials=[{'status':'fetched','text':QUOTE,'published':'2026-10-14','url':'https://example.com/article',
                 'observed_at':'2026-10-14T12:00:00Z','sha256':'synthetic-hash'}]
        choices=[{'trial':0,'decision':'ADOPT','reason':'Synthetic original dated content answers a research question.','quote':QUOTE}]
        with tempfile.TemporaryDirectory() as td:
            home=Path(td)
            with patch.object(S,'HOME',home):
                S.install_adoptions(trials,choices)
                with patch.object(S.research,'fetch',return_value=(b'<html>synthetic</html>','text/html')) as fetch,patch.object(S.research,'Page',return_value=SimpleNamespace(title='Synthetic article',text=QUOTE*20,published='2026-10-14')):
                    result=S.public_followup()
            self.assertEqual(len(result['sources']),1);fetch.assert_called_once_with('https://example.com/article',['example.com'])
            self.assertTrue((home/'research/sources.md').exists())

    def test_fixed_window_keeps_sold_ideas_and_never_rewrites_prior_review(self):
        import json
        from pathlib import Path
        def q(price,at):return {'price':price,'quote_at':at,'valuation_eligible':True}
        d={'decision_id':'synthetic-original','ticker':'EXAMPLE','action':'BUY',
           'decided_at':'2026-09-01T15:00:00Z','review_dates':['2026-09-22','2026-09-29'],
           'review_reference':{'company':q('100','2026-09-01T14:59:00Z'),'spy':q('200','2026-09-01T14:59:00Z')}}
        account={'decisions':[d],'quotes':{'SPY':q('220','2026-10-14T15:00:00Z')}}
        with tempfile.TemporaryDirectory() as td:
            home=Path(td);reviews=home/'fixed-window-reviews';reviews.mkdir()
            first=reviews/(S.review_key(d,'2026-09-22')+'.json');first.write_text('{"original":"unchanged"}')
            with patch.object(S.paper,'get_quote',return_value=q('105','2026-10-14T15:00:00Z')) as fetch,patch.object(S.paper,'validate_mark',side_effect=lambda x:x):
                rows,total=S.fixed_observations(account,'2026-10-14',home)
            self.assertEqual(total,1);self.assertEqual(rows[0]['scheduled_review'],'2026-09-29')
            self.assertTrue(rows[0]['observed_late']);self.assertEqual(rows[0]['excess_percentage_points'],'-5.00')
            self.assertEqual(first.read_text(),'{"original":"unchanged"}');fetch.assert_called_once()

    def test_raw_reference_is_judged_at_its_own_fetch_time(self):
        # S590: saved/account quotes are raw; without this no comparison was ever possible.
        from pathlib import Path
        def raw(price,at):return {'ticker':'X','price':price,'quote_at':at,'fetched_at':at,'raw_archive':'a'}
        def judged(price,at):return {'price':price,'quote_at':at,'valuation_eligible':True}
        calls=[]
        def mark(x,now=None):
            calls.append(now)
            return dict(x,valuation_eligible=True,valuation_label='last_regular_trade') if now else x
        d={'ticker':'EXAMPLE','decided_at':'2026-10-13T21:13:00Z','review_dates':['2026-11-03']}
        legacy={'ticker':'OTHER','decided_at':'2026-10-16T18:54:00Z','review_dates':['2026-11-06'],
                'review_reference':{'company':{'quote_at':'2026-10-16T18:50:00Z'},'spy':{'quote_at':'2026-10-16T18:50:00Z'}}}
        account={'decisions':[d,legacy],'quotes':{'SPY':judged('220','2026-11-06T21:00:00Z'),
                 'EXAMPLE':judged('110','2026-11-06T21:00:01Z'),'OTHER':judged('50','2026-11-06T21:00:01Z')}}
        with tempfile.TemporaryDirectory() as td:
            home=Path(td);(home/'reports').mkdir()
            (home/'reports/r.json').write_text(json.dumps({'created_at':'2026-10-13T21:00:00Z',
                'quotes':{'EXAMPLE':raw('100','2026-10-13T20:00:00Z'),'SPY':raw('200','2026-10-13T20:00:00Z')}}))
            with patch.object(S.paper,'validate_mark',side_effect=mark):
                rows,_=S.fixed_observations(account,'2026-11-07',home)
        first,old=rows
        self.assertTrue(first['comparison_available'],first.get('comparison_gap'))
        self.assertEqual(first['excess_percentage_points'],'0.00')
        self.assertEqual(sorted(c for c in calls if c),['2026-10-13T20:00:00Z']*2)
        self.assertFalse(old['comparison_available'])  # timestamp-only reference: never judged, never backfilled

    def test_current_mark_is_judged_at_its_fetch_time_on_the_observation_date(self):
        # S624: the 11-14 recovery ran 12 h after its 09:30 snapshot; by wall clock every
        # quote was stale and 4 valid comparisons were saved as unavailable.
        from pathlib import Path
        def ref(price):return {'price':price,'quote_at':'2026-10-13T20:00:00Z','valuation_eligible':True}
        def raw(price):return {'price':price,'quote_at':'2026-11-13T20:59:00Z','fetched_at':'2026-11-14T14:30:01Z'}
        calls=[]
        def mark(x,now=None):  # stale unless judged at a given time
            calls.append(now);return dict(x,valuation_eligible=now is not None)
        d={'ticker':'EXAMPLE','decided_at':'2026-10-13T20:00:00Z','review_dates':['2026-11-07'],
           'review_reference':{'company':ref('100'),'spy':ref('200')}}
        account={'decisions':[d],'quotes':{'EXAMPLE':raw('110'),'SPY':raw('210')}}
        for date,expect in (('2026-11-14',True),('2026-11-15',False)):
            calls.clear()
            with self.subTest(date=date),tempfile.TemporaryDirectory() as td,patch.object(S.paper,'validate_mark',side_effect=mark):
                rows,_=S.fixed_observations(account,date,Path(td))
                self.assertEqual(rows[0]['comparison_available'],expect,rows[0].get('comparison_gap'))
                self.assertEqual(calls,['2026-11-14T14:30:01Z']*2 if expect else [None]*2)
                if expect:self.assertEqual(rows[0]['excess_percentage_points'],'5.00')

    def test_decision_reference_stores_its_contemporaneous_verdict(self):
        raw={'ticker':'EXAMPLE','price':'10','quote_at':'2026-10-14T18:45:00Z','fetched_at':'2026-10-14T18:45:01Z',
             'raw_archive':'archive/path','source':'s','url':'u'}
        account={'created_at':'2026-10-14T18:45:02Z','quotes':{'EXAMPLE':raw,'SPY':dict(raw,ticker='SPY')}}
        calls=[]
        def mark(x,now=None):
            calls.append(now);return dict(x,valuation_eligible=True,valuation_label='current_regular_trade')
        with patch.object(S.paper,'validate_mark',side_effect=mark):
            ready,_=S.qualify_decisions(DEC,EV,account,'2026-10-14','am')
        ref=ready['decisions'][0]['review_reference']['company']
        self.assertTrue(ref['valuation_eligible']);self.assertEqual(ref['valuation_label'],'current_regular_trade')
        self.assertEqual(ref['fetched_at'],raw['fetched_at']);self.assertNotIn('raw_archive',ref)
        self.assertEqual(calls,[raw['fetched_at']]*2)

    def test_missing_original_benchmark_is_not_invented(self):
        from pathlib import Path
        d={'ticker':'EXAMPLE','decided_at':'2026-09-01T15:00:00Z','review_dates':['2026-09-22']}
        with tempfile.TemporaryDirectory() as td,patch.object(S.paper,'validate_mark',side_effect=lambda x:x):
            rows,_=S.fixed_observations({'decisions':[d],'quotes':{'EXAMPLE':{},'SPY':{}}},'2026-10-14',Path(td))
        self.assertFalse(rows[0]['comparison_available']);self.assertIsNone(rows[0]['original_reference'])

    def test_primary_evidence_and_stable_identity(self):
        a,_=S.qualify_decisions(DEC,EV,{},'2026-10-14','am')
        b,_=S.qualify_decisions(DEC,EV,{},'2026-10-14','am')
        self.assertEqual(a,b);self.assertEqual(a['decisions'][0]['evidence'][0]['url'],'https://example.com/filing')

    def test_morning_never_turns_into_late_buy(self):
        d=copy.deepcopy(DEC);d['decisions'][0]['action']='BUY'
        with self.assertRaisesRegex(ValueError,'morning_plans_only'):S.qualify_decisions(d,EV,{},'2026-10-14','am')

    def test_unknown_company_refused(self):
        d=copy.deepcopy(DEC);d['decisions'][0]['ticker']='OTHER'
        with self.assertRaises(ValueError):S.qualify_decisions(d,EV,{},'2026-10-14','pm')

    def test_stale_research_refused(self):
        ev=copy.deepcopy(EV);ev['companies'][0]['recorded_at']='2020-01-01T00:00:00Z'
        with self.assertRaisesRegex(ValueError,'research_not_current'):S.qualify_decisions(DEC,ev,{},'2026-10-14','pm')

    def test_invented_quote_refused(self):
        d=copy.deepcopy(DEC);d['decisions'][0]['evidence'][0]['quote']='Invented revenue was 200 units and growing very fast.'
        with self.assertRaisesRegex(ValueError,'decision_quote_or_date_unverified'):S.qualify_decisions(d,EV,{},'2026-10-14','pm')

    def test_review_dates_skip_holiday_and_weekend(self):
        self.assertEqual(S.review_dates('2026-11-05')[0],'2026-11-27')
        self.assertEqual(S.review_dates('2026-10-17')[0],'2026-11-09')

    def test_sent_slot_short_circuits_before_research_and_trades(self):
        import json
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            home=Path(td);(home/'delivery').mkdir();(home/'delivery/2026-10-14-am.json').write_text(json.dumps({'status':'sent'}))
            with patch.object(S,'HOME',home),patch.object(S,'snapshot') as snap,patch.object(S,'refresh_research') as research:
                result=S.daily('am',True,'2026-10-14',home)
            self.assertEqual(result['status'],'already_sent');snap.assert_not_called();research.assert_not_called()

    def test_uncertain_slot_never_resends(self):
        import json
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            home=Path(td);(home/'delivery').mkdir();(home/'delivery/2026-10-14-pm.json').write_text(json.dumps({'status':'sending_outcome_unknown_until_confirmed'}))
            with patch.object(S,'HOME',home),patch.object(S,'snapshot') as snap:
                with self.assertRaisesRegex(ValueError,'prior_delivery_requires_reconciliation'):S.daily('pm',True,'2026-10-14',home)
            snap.assert_not_called()

    def test_failed_prose_review_keeps_every_attempt_and_a_sanitized_summary(self):
        import json
        from pathlib import Path
        from contextlib import nullcontext
        verdicts=iter(['Draft states a PRIVATEWORD date.','The evidence does not show PRIVATEWORD.','The evidence does not show it.'])
        def review(*a):return json.dumps({'passed':False,'issues':[next(verdicts)]})
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            with patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S.media,'complete',return_value='draft'), \
                    patch.object(S.research,'structured_review',side_effect=review):
                with self.assertRaisesRegex(ValueError,'weekly_review_failed'):
                    S.checked_prose('system',{},'task',audit=S.prose_audit(folder,'checks.json','stockscorecard'))
            checks=json.loads((folder/'checks.json').read_text())
            self.assertEqual((checks['attempt'],len(checks['earlier'])),(2,2))
            # S735: the draft each verdict judged stays beside it (private folder).
            self.assertEqual([a['draft'] for a in checks['earlier']+[checks]],['draft']*3)
            self.assertEqual(oct((folder/'checks.json').stat().st_mode)[-3:],'600')
            raw=(folder/'prose-failure-summary.json').read_text();summary=json.loads(raw)
            self.assertEqual((summary['code'],summary['attempts']),('weekly_review_failed',3))
            self.assertEqual(summary['review_categories'],{'invented or unsupported date':1,'claim not supported by the evidence':2})
            self.assertNotIn('PRIVATEWORD',raw)

    def test_passed_prose_review_leaves_no_failure_summary(self):
        import json
        from pathlib import Path
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            with patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S.media,'complete',return_value='draft'), \
                    patch.object(S.research,'structured_review',return_value=json.dumps({'passed':True,'issues':[]})):
                self.assertEqual(S.checked_prose('system',{},'task',audit=S.prose_audit(folder,'checks.json','stockscorecard')),'draft')
            self.assertFalse((folder/'prose-failure-summary.json').exists())

    def test_scorecard_preview_has_no_mail_trade_or_live_review_write(self):
        from pathlib import Path
        from contextlib import nullcontext
        account={'decisions':[],'report':'Synthetic canonical account','report_id':'fixture'}
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            with patch.object(S,'ROOT',folder),patch.object(S,'HOME',folder), \
                    patch.object(S,'snapshot',return_value=account), \
                    patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'Ledger'), \
                    patch.object(S.paper,'tax_export',return_value={'dispositions':[]}), \
                    patch.object(S,'policy',return_value='Synthetic paper policy only.'), \
                    patch.object(S,'checked_prose',return_value='No mature decisions; synthetic account only.') as narrative, \
                    patch.object(S.sender,'send_verified_once') as send,patch.object(S.paper,'apply') as apply:
                result=S.scorecard(False,'2026-10-14',folder)
            self.assertEqual(result['status'],'preview');send.assert_not_called();apply.assert_not_called()
            narrative.assert_not_called()
            self.assertIn('No recorded decision has reached', (folder/'preview.md').read_text())
            self.assertTrue((folder/'preview.md').exists())
            self.assertFalse((folder/'fixed-window-reviews').exists())
            self.assertFalse((folder/'digests').exists())

    def test_completed_scorecard_stays_out_of_shared_digest_ingestion(self):
        from pathlib import Path
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);home=root/'private/stock-paper';home.mkdir(parents=True)
            folder=home/'runs';folder.mkdir()
            account={'decisions':[],'report':'Synthetic private account','report_id':'fixture'}
            with patch.object(S,'ROOT',root),patch.object(S,'HOME',home),patch.object(S,'snapshot',return_value=account),patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'Ledger'),patch.object(S.paper,'tax_export',return_value={'dispositions':[]}),patch.object(S,'policy',return_value='Synthetic policy'),patch.object(S,'checked_prose',return_value='Synthetic private scorecard'):
                S.scorecard(True,'2026-10-14',folder)
            self.assertTrue((home/'digests/stock-scorecard-latest.md').exists())
            self.assertFalse((root/'digests').exists())

    @staticmethod
    def observation(i,quote_chars=9000):
        quote={'price':'1.00','quote_at':'2026-11-06T21:00:01Z','raw_archive':'x'*quote_chars}
        return {'decision':{'ticker':'EX%d'%i,'action':'BUY','decided_at':'2026-10-%02dT14:45:00Z'%(i+1),
                            'reason':'Synthetic reason.','evidence':[{'id':1,'quote':QUOTE}],
                            'idempotency_key':'k%d'%i,'review_dates':['2026-10-30']},
                'scheduled_review':'2026-10-30','observed_on':'2026-11-07','observed_late':True,
                'original_reference':{'company':quote,'spy':quote},'current_company_quote':quote,
                'current_spy_quote':quote,'comparison_available':True,'price_return_percent':'1.00',
                'spy_price_return_percent':'0.50','excess_percentage_points':'0.50','notice':'n'}

    def test_narrative_view_drops_quote_records_and_keeps_budget(self):
        count=lambda text:len(text)//4
        due=[self.observation(i) for i in range(3)];prior=[self.observation(i+10) for i in range(3)]
        views=S.narrative_observations(due,prior,budget=10**6,count=count)
        self.assertEqual([len(views[0]),len(views[1]),views[2]],[3,3,0])
        self.assertNotIn('raw_archive',json.dumps(views))
        self.assertEqual(views[0][0]['ticker'],'EX0')
        self.assertIn('evidence',views[0][0]);self.assertNotIn('evidence',views[1][0])
        self.assertNotIn('idempotency_key',views[0][0])
        one=count(json.dumps(S.observation_view(due[0])))
        # Due rows are this pass's subject; prior reviews fill what is left, newest first.
        due_views,prior_views,left=S.narrative_observations(due,prior,budget=one*3+count(json.dumps(S.observation_view(prior[-1],False))),count=count)
        self.assertEqual((len(due_views),[v['ticker'] for v in prior_views],left),(3,['EX12'],2))

    def test_overdue_backlog_scorecard_fits_worker_and_keeps_full_table(self):
        # S590 regression: 18 overdue rows of ~2,600 tokens were a 52K request.
        from pathlib import Path
        from contextlib import nullcontext
        count=lambda text:len(text)//4
        rows=[self.observation(i) for i in range(18)]
        self.assertGreater(count(json.dumps(rows)),32768)
        seen={}
        def prose(system,data,task,audit=None):
            seen['tokens']=count(system+'\n'+json.dumps(data));seen['data']=data;return 'Synthetic narrative.'
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);account={'decisions':[],'report':'Synthetic account','report_id':'fixture'}
            with patch.object(S,'ROOT',folder),patch.object(S,'HOME',folder),patch.object(S,'snapshot',return_value=account), \
                    patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'Ledger'), \
                    patch.object(S.paper,'tax_export',return_value={}),patch.object(S,'policy',return_value='Synthetic policy'), \
                    patch.object(S,'fixed_observations',return_value=(rows,18)),patch.object(S.media,'token_count',side_effect=count), \
                    patch.object(S,'checked_prose',side_effect=prose):
                S.scorecard(False,'2026-11-07',folder)
                report=(folder/'preview.md').read_text()
        self.assertLess(seen['tokens'],32768-2300)
        self.assertEqual(len(seen['data']['due_21_28_day_reviews']),18)
        self.assertEqual(seen['data']['comparable_rows_not_in_this_narrative'],0)
        self.assertEqual(report.count('| EX'),18)
        self.assertNotIn('exceeded its review size limit',report)
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);account={'decisions':[],'report':'Synthetic account','report_id':'fixture'}
            with patch.object(S,'ROOT',folder),patch.object(S,'HOME',folder),patch.object(S,'snapshot',return_value=account), \
                    patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'Ledger'), \
                    patch.object(S.paper,'tax_export',return_value={}),patch.object(S,'policy',return_value='Synthetic policy'), \
                    patch.object(S,'fixed_observations',return_value=(rows,18)),patch.object(S.media,'token_count',side_effect=count), \
                    patch.object(S,'NARRATIVE_TOKENS',count(json.dumps(S.observation_view(rows[0])))*5), \
                    patch.object(S,'checked_prose',side_effect=prose):
                S.scorecard(False,'2026-11-07',folder)
                report=(folder/'preview.md').read_text()
        self.assertEqual(len(seen['data']['due_21_28_day_reviews']),5)
        self.assertEqual(report.count('| EX'),18)
        self.assertIn('13 comparable row(s) were left out',report)

    def test_rejected_scorecard_narrative_is_withheld_but_the_report_still_ships(self):
        # S785: a review rejection failed the whole run (10-31, 11-07, 11-14, 12-19).
        from pathlib import Path
        from contextlib import nullcontext
        rows=[self.observation(i,quote_chars=10) for i in range(3)]
        def rejected(system,data,task,audit=None):
            raise ValueError('weekly_review_failed')
        def other_failure(system,data,task,audit=None):
            raise ValueError('review_schema_invalid')
        for prose,expect in ((rejected,'withheld'),(other_failure,'raises')):
            with self.subTest(expect=expect),tempfile.TemporaryDirectory() as td:
                folder=Path(td);account={'decisions':[],'report':'Synthetic canonical account','report_id':'fixture'}
                with patch.object(S,'ROOT',folder),patch.object(S,'HOME',folder),patch.object(S,'snapshot',return_value=account), \
                        patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'Ledger'), \
                        patch.object(S.paper,'tax_export',return_value={}),patch.object(S,'policy',return_value='Synthetic policy'), \
                        patch.object(S,'fixed_observations',return_value=(rows,3)), \
                        patch.object(S.media,'token_count',side_effect=lambda text:len(text)//4), \
                        patch.object(S,'checked_prose',side_effect=prose):
                    if expect=='raises':
                        with self.assertRaisesRegex(ValueError,'review_schema_invalid'):
                            S.scorecard(False,'2026-12-19',folder)
                        continue
                    result=S.scorecard(False,'2026-12-19',folder)
                report=(folder/'preview.md').read_text()
                self.assertTrue(result['narrative_withheld']);self.assertEqual(result['status'],'preview')
                self.assertIn('did not pass this week\'s independent review, so it is withheld',report)
                self.assertIn('3 fixed-window observation(s) have verified prices',report)
                self.assertIn('Synthetic canonical account',report)
                self.assertEqual(report.count('| EX'),3)
                self.assertNotIn('Synthetic reason.',report)
                self.assertFalse((folder/'fixed-window-reviews').exists())

    def test_only_comparable_rows_are_narrated_and_the_rest_counted(self):
        from pathlib import Path
        from contextlib import nullcontext
        rows=[self.observation(i,quote_chars=10) for i in range(5)]
        for row in rows[2:]:
            for k in ('price_return_percent','spy_price_return_percent','excess_percentage_points'):row.pop(k)
            row.update(comparison_available=False,comparison_gap='unavailable')
        seen={}
        def prose(system,data,task,audit=None):seen['data']=data;seen['system']=system;return 'Synthetic narrative.'
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);account={'decisions':[],'report':'Synthetic account','report_id':'fixture'}
            with patch.object(S,'ROOT',folder),patch.object(S,'HOME',folder),patch.object(S,'snapshot',return_value=account), \
                    patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'Ledger'), \
                    patch.object(S.paper,'tax_export',return_value={}),patch.object(S,'policy',return_value='Synthetic policy'), \
                    patch.object(S,'fixed_observations',return_value=(rows,5)),patch.object(S.media,'token_count',side_effect=lambda t:len(t)//4), \
                    patch.object(S,'checked_prose',side_effect=prose):
                S.scorecard(False,'2026-11-07',folder)
                report=(folder/'preview.md').read_text()
        self.assertEqual([v['ticker'] for v in seen['data']['due_21_28_day_reviews']],['EX0','EX1'])
        self.assertEqual(seen['data']['rows_without_verified_comparison'],3)
        self.assertIn('do not compute durations',seen['system'])
        # S590: price pairs alone cannot show why an idea moved; the writer is not asked to say.
        self.assertIn('do not attribute any result',seen['system'])
        self.assertNotIn('Distinguish facts',seen['system'])
        self.assertIn('3 other observation(s) have no matching verified',report)
        self.assertEqual(report.count('| EX'),5)

    def test_no_comparable_observation_gets_fixed_text_not_model_prose(self):
        # S590: 18 rows, none with a verified price pair; the model invented outcomes.
        from pathlib import Path
        from contextlib import nullcontext
        rows=[self.observation(i,quote_chars=10) for i in range(18)]
        for row in rows:
            for k in ('price_return_percent','spy_price_return_percent','excess_percentage_points'):row.pop(k)
            row.update(comparison_available=False,comparison_gap='unavailable')
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);account={'decisions':[],'report':'Synthetic account','report_id':'fixture'}
            with patch.object(S,'ROOT',folder),patch.object(S,'HOME',folder),patch.object(S,'snapshot',return_value=account), \
                    patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'Ledger'), \
                    patch.object(S.paper,'tax_export',return_value={}),patch.object(S,'policy',return_value='Synthetic policy'), \
                    patch.object(S,'fixed_observations',return_value=(rows,18)), \
                    patch.object(S,'checked_prose') as prose:
                result=S.scorecard(False,'2026-11-07',folder)
                report=(folder/'preview.md').read_text()
                checks=json.loads((folder/'scorecard-checks.json').read_text())
        prose.assert_not_called()
        self.assertEqual(result['status'],'preview')
        self.assertIn('18 fixed-window observation(s) are recorded, but none has matching verified',report)
        self.assertEqual(report.count('| EX'),18)
        self.assertEqual(checks['method'],'deterministic_no_comparable_observations')

class SimpleCursor:
    def __init__(self,row):self.row=row
    def fetchone(self):return self.row

if __name__=='__main__':unittest.main()
