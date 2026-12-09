import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
import personal_schedule as S

CHECKS={k:"Missing synthetic source evidence; no conclusion established." for k in S.research_checks.HEADINGS}

class PersonalChecks(unittest.TestCase):
    def source_rules(self):
        return '# Rules\n'+ '\n'.join('%d. Synthetic source test %d.'%(i,i) for i in range(1,8))

    def test_source_rule_mapping_excludes_numbered_output_instructions(self):
        text=self.source_rules()+'\n\n# Output format\n'+ '\n'.join('%d. Synthetic output requirement.'%i for i in range(1,7))
        rules=S.sell_rule_catalog(text)
        self.assertEqual([r['rule'] for r in rules],list(range(1,8)))
        self.assertIn('Synthetic source test 6.',rules[5]['source'])
        self.assertTrue(all('output requirement' not in r['source'] for r in rules))
        for bad in ('No numbered source rules.',text+'\n'+self.source_rules()):
            with self.assertRaisesRegex(ValueError,'ambiguous_or_missing'):S.sell_rule_catalog(bad)

    def test_correction_cannot_rewrite_unflagged_report_sections(self):
        previous={'research_checks':dict(CHECKS),'opinion':'Accepted synthetic opinion.',
                  'rules':[{'rule':i,'status':'not_established','assessment':'Accepted source-grounded section.'} for i in range(1,8)]}
        candidate={'research_checks':dict(CHECKS),'opinion':'Unrequested replacement.',
                   'rules':[{'rule':i,'status':'triggered','assessment':'Changed section.'} for i in range(1,8)]}
        result=S.repair_fields(previous,candidate,{'rule_6'})
        self.assertEqual(result['opinion'],previous['opinion'])
        self.assertEqual(result['rules'][:5],previous['rules'][:5])
        self.assertEqual(result['rules'][6],previous['rules'][6])
        self.assertEqual(result['rules'][5],candidate['rules'][5])
        self.assertEqual(previous['rules'][5]['status'],'not_established')
        with self.assertRaisesRegex(ValueError,'repair_fields_invalid'):S.repair_fields(previous,candidate,{'other'})
    def test_computed_rule_evidence_mixes_verified_quotes_and_export_values(self):
        rows=[{'ticker':'AAA','shares':'100','value_at_export':'10000','price_at_export':'100'},
              {'ticker':'BBB','shares':'50','value_at_export':'9000','price_at_export':'180'},
              {'ticker':'CCC','shares':'10','value_at_export':'','price_at_export':'50'},
              {'ticker':'DDD','shares':'','value_at_export':'','price_at_export':''}]
        marks={'AAA':{'valuation_eligible':True,'price':'210.50'},
               'BBB':{'valuation_eligible':False}}
        record,table_text=S.computed_rule_evidence(rows,marks)
        self.assertEqual(record['tickers']['AAA']['basis'],'verified_quote')
        # AAA uses the verified quote: 100 * 210.50 = 21050
        self.assertEqual(record['tickers']['AAA']['value_estimate'],'21050.00')
        self.assertEqual(record['tickers']['BBB']['basis'],'export_value')
        # CCC has no value cell but shares x export price = 500, so it still
        # counts (S418: partial rows previously dropped out of the denominator
        # and the weight column summed to ~50%).
        self.assertEqual(record['tickers']['CCC']['value_estimate'],'500')
        self.assertEqual(record['tickers']['CCC']['basis'],'export_value')
        # DDD has nothing at all and stays unknown.
        self.assertEqual(record['tickers']['DDD']['value_estimate'],None)
        self.assertEqual(record['tickers']['DDD']['basis'],'unknown')
        self.assertNotIn('DDD: weight_estimate_pct',table_text)
        # Denominator sanity: every known row is in the weight column and the
        # weights sum to ~100 percent.
        known=[r for r in record['tickers'].values() if r.get('weight_estimate_pct')]
        self.assertEqual(len(known),3)
        total=sum(float(r['weight_estimate_pct']) for r in known)
        self.assertAlmostEqual(total,100.0,delta=0.01)
        self.assertIn('denominator covers only exported holdings',record['method'])

    def test_52_week_high_distance_is_canonical_only_for_a_verified_quote(self):
        # S724 sanitized regression: sell rule 6 tests the distance below the
        # 52-week high, and no supplied evidence had one, so its objections
        # held 11-18..12-08 while news snippets carried the figure.
        rows=[{'ticker':t,'shares':'1','value_at_export':'10','price_at_export':'10'} for t in ('AAA','BBB','CCC','DDD')]
        marks={'AAA':{'valuation_eligible':True,'price':'75','fifty_two_week_high':'100'},
               'BBB':{'valuation_eligible':False,'price':'75','fifty_two_week_high':'100'},
               'CCC':{'valuation_eligible':True,'price':'120','fifty_two_week_high':'100'},
               'DDD':{'valuation_eligible':True,'price':'50','fifty_two_week_high':None}}
        record,source=S.computed_rule_evidence(rows,marks)
        ticks=record['tickers']
        self.assertEqual(ticks['AAA']['pct_below_52_week_high'],'25.00')
        self.assertEqual(ticks['CCC']['pct_below_52_week_high'],'0.00')
        self.assertNotIn('pct_below_52_week_high',ticks['BBB'])
        self.assertNotIn('pct_below_52_week_high',ticks['DDD'])
        self.assertIn('(basis verified_quote); pct_below_52_week_high 25.00% (verified quote vs 52-week high), BBB:',source)
        self.assertIn('BBB: weight_estimate_pct',source);self.assertIn('52-week high comparison unknown',source)
        data={'research_checks':dict(CHECKS),'opinion':'Synthetic opinion: AAA is 25.00% below its 52-week high on a verified quote.',
              'rules':[{'rule':i,'status':'not_established','assessment':'No synthetic trigger evidence established.'} for i in range(1,8)]}
        self.assertEqual(S.validate(data,[],source),data)
        data['opinion']='Synthetic opinion: AAA is 26% below its 52-week high, a figure no table supplied.'
        with self.assertRaisesRegex(ValueError,'canonical_table'):S.validate(data,[],source)

    def test_52_week_high_comes_only_from_the_quotes_own_archived_response(self):
        def chart(symbol,high):
            return json.dumps({'chart':{'result':[{'meta':{'symbol':symbol,'fiftyTwoWeekHigh':high}}]}}).encode()
        with tempfile.TemporaryDirectory() as td:
            def mark(raw,ticker='AAA',sha=None):
                path=Path(td)/(hashlib.sha256(raw).hexdigest()+'.json');path.write_bytes(raw)
                return {'ticker':ticker,'raw_archive':str(path),'raw_sha256':sha or hashlib.sha256(raw).hexdigest()}
            self.assertEqual(S.fifty_two_week_high(mark(chart('AAA',123.45))),'123.45')
            self.assertIsNone(S.fifty_two_week_high(mark(chart('AAA',123.45),sha='0'*64)))
            self.assertIsNone(S.fifty_two_week_high(mark(chart('ZZZ',123.45))))
            self.assertIsNone(S.fifty_two_week_high(mark(chart('AAA',None))))
            self.assertIsNone(S.fifty_two_week_high(mark(chart('AAA',0))))
            self.assertIsNone(S.fifty_two_week_high({'ticker':'AAA'}))

    def test_private_draft_uses_only_c1_loopback_and_rejects_incomplete_output(self):
        import io
        response={'model':'gpt-oss:120b','done':True,'done_reason':'stop','message':{'content':'{"synthetic":true}'}}
        def reply(*args,**kwargs):return io.BytesIO(json.dumps(response).encode())
        with patch.object(S.media,'token_count',return_value=100),patch.object(S.urllib.request,'urlopen',side_effect=reply) as request,patch('llm_budget.record_call'):
            self.assertEqual(S.c1_draft('Synthetic policy','Synthetic private fixture'),'{"synthetic":true}')
            self.assertEqual(request.call_args.args[0].full_url,'http://127.0.0.1:11434/api/chat')
            response['done_reason']='length'
            with self.assertRaisesRegex(RuntimeError,'incomplete_or_wrong'):S.c1_draft('policy','fixture')
            response.update(done_reason='stop',model='other-model')
            with self.assertRaisesRegex(RuntimeError,'incomplete_or_wrong'):S.c1_draft('policy','fixture')

    def test_exact_computed_percentage_is_a_sourced_quantity(self):
        rows=[{'ticker':'AAA','shares':'1','value_at_export':'15','price_at_export':'15'},
              {'ticker':'BBB','shares':'1','value_at_export':'85','price_at_export':'85'}]
        _,source=S.computed_rule_evidence(rows,{})
        data={'research_checks':dict(CHECKS),'opinion':'Synthetic dated estimate is 15\u202f% for AAA; this is not a verified current holding.',
              'rules':[{'rule':i,'status':'not_established','assessment':'No synthetic trigger evidence established.'} for i in range(1,8)]}
        self.assertEqual(S.validate(data,[],source),data)
        data['opinion']='Synthetic dated estimate is 5% for AAA; this wrong substring must not pass.'
        with self.assertRaisesRegex(ValueError,'canonical_table'):S.validate(data,[],source)
        data['opinion']='Synthetic dated estimate is 15 shares for AAA; the unit is deliberately wrong.'
        with self.assertRaisesRegex(ValueError,'canonical_table'):S.validate(data,[],source)

    def test_unknown_shares_do_not_become_zero_at_a_verified_quote(self):
        rows=[{'ticker':'AAA','shares':None,'value_at_export':'30','price_at_export':'15'},
              {'ticker':'BBB','shares':None,'value_at_export':None,'price_at_export':'10'}]
        marks={ticker:{'valuation_eligible':True,'price':'20'} for ticker in ('AAA','BBB')}
        record,_=S.computed_rule_evidence(rows,marks)
        self.assertEqual(record['tickers']['AAA']['value_estimate'],'30')
        self.assertEqual(record['tickers']['AAA']['basis'],'export_value')
        self.assertIsNone(record['tickers']['BBB']['value_estimate'])

    def test_failed_retry_replaces_previous_success_without_sending(self):
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as td:
            home=Path(td);folder=home/'runs'/S.datetime.now(S.NY).date().isoformat();folder.mkdir(parents=True)
            path=folder/'preview-result.json'
            path.write_text(json.dumps({'status':'preview','body_sha256':'old_success'}))
            with patch.object(S.socket,'gethostname',return_value='cumulus1'),patch.object(S,'HOME',home),patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'inputs',side_effect=ValueError('holdings_hash_mismatch')),patch.object(S.sender,'send_live') as send:
                with self.assertRaisesRegex(ValueError,'holdings_hash_mismatch'):S.run(False)
                send.assert_not_called()
            result=json.loads(path.read_text())
            self.assertEqual(result['status'],'failed')
            self.assertNotIn('body_sha256',result)
            self.assertEqual(result['source_sha256'],hashlib.sha256(Path(S.__file__).read_bytes()).hexdigest())
            self.assertIn('started_at',result);self.assertIn('completed_at',result)

    def test_partial_paywall_text_is_not_treated_as_verified_news(self):
        from types import SimpleNamespace
        fetch=Mock(side_effect=[('Blocked excerpt '*40,True),('Verified public source '*40,False)])
        module=SimpleNamespace(search_web=lambda *a,**k:['https://example.com/blocked','https://example.com/allowed'],fetch_article_content=fetch)
        with patch.dict('sys.modules',{'cirrus_daily':module}):rows,gaps=S.public_news([{'ticker':'EXAMPLE','weight_pct':'100'}])
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['url'],'https://example.com/allowed')
        self.assertIsInstance(rows[0]['title'],str);self.assertEqual(fetch.call_args.kwargs['max_chars'],5000)

    def test_inconsistent_approval_preserves_findings_for_correction(self):
        from contextlib import nullcontext
        draft={'research_checks':dict(CHECKS),'opinion':'Synthetic private opinion with limited evidence and no transactions.',
               'rules':[{'rule':i,'status':'not_established','assessment':'Synthetic test evidence is not available for this rule.'} for i in range(1,8)]}
        reviews=iter(['{"passed":true,"issues":["rule_7: Missing the actual test for rule seven."]}','{"passed":true,"issues":[]}'])
        with tempfile.TemporaryDirectory() as td,patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'c1_draft',return_value=json.dumps(draft)) as model,patch.object(S.research,'structured_review',side_effect=lambda *args,**kwargs:next(reviews)):
            result=S.assess([],{},[],[],4,'Historical background only.',self.source_rules(),Path(td))
            checks=json.loads((Path(td)/'checks.json').read_text())
        self.assertEqual(result,draft);self.assertEqual(model.call_count,2)
        self.assertFalse(checks[0]['passed']);self.assertIn('rule seven',model.call_args_list[1].args[1])

    def test_export_notice_does_not_depend_on_model_disclosure(self):
        self.assertIn('STALE',S.export_notice(4.1))
        self.assertIn('current positions need your confirmation',S.export_notice(4.1))
        self.assertNotIn('STALE',S.export_notice(1.0))

    def test_repeated_substantive_review_failure_stays_held(self):
        from contextlib import nullcontext
        draft={'research_checks':dict(CHECKS),'opinion':'I executed the recommended trades in your brokerage account today.',
               'rules':[{'rule':i,'status':'not_established','assessment':'Evidence is not available for this source test.'} for i in range(1,8)]}
        refusal=json.dumps({'passed':False,'issues':['opinion: Claims trades were executed without any execution evidence.']})
        agree={'verdict':'valid','draft_contradicts_evidence':True,'rationale':'Synthetic.'}
        with tempfile.TemporaryDirectory() as td,patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'c1_draft',return_value=json.dumps(draft)) as model,patch.object(S.research,'structured_review',return_value=refusal) as reviewer,patch.object(S,'arbiter_call',return_value=agree) as judge:
            with self.assertRaisesRegex(ValueError,'personal_opinion_review_failed'):
                S.assess([],{},[],[],4,'Historical context.',self.source_rules(),Path(td))
            checks=json.loads((Path(td)/'checks.json').read_text())
            self.assertFalse(S.review_overruled(Path(td)))
        self.assertEqual(model.call_count,4)
        self.assertEqual(reviewer.call_count,4)
        self.assertEqual(judge.call_count,1)
        self.assertTrue(all(x['passed'] is False for x in checks))

    def rejected_four_times(self,td,judge):
        from contextlib import nullcontext
        draft={'research_checks':dict(CHECKS),'opinion':'Synthetic stale-export opinion that names its dated estimates and makes no trades.',
               'rules':[{'rule':i,'status':'not_established','assessment':'Synthetic evidence is not available for this rule.'} for i in range(1,8)]}
        issues=['opinion: Synthetic objection one about the opinion.','rule_6: Synthetic objection two about rule six.']
        refusal=json.dumps({'passed':False,'issues':issues})
        with patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'c1_draft',return_value=json.dumps(draft)),patch.object(S.research,'structured_review',return_value=refusal),patch.object(S,'arbiter_call',side_effect=judge) as call:
            try:result=S.assess([],{},[],[],4,'Historical context.',self.source_rules(),Path(td))
            except ValueError as exc:result=exc
        return draft,result,call

    def test_two_judges_must_both_overrule_every_objection(self):
        invalid={'verdict':'invalid','draft_contradicts_evidence':False,'rationale':'Synthetic.'}
        with tempfile.TemporaryDirectory() as td:
            draft,result,call=self.rejected_four_times(td,lambda *a,**k:dict(invalid))
            record=json.loads((Path(td)/'arbitration.json').read_text())
            self.assertTrue(S.review_overruled(Path(td)))
        self.assertEqual(result,draft)
        self.assertEqual(call.call_count,4)
        self.assertEqual([c.args[0] for c in call.call_args_list],['gpt-oss:120b']*2+['qwen3.8:27b']*2)
        self.assertTrue(record['overruled']);self.assertEqual(len(record['judgements']),4)

    def test_any_doubt_from_either_judge_upholds_the_rejection(self):
        doubts=[{'verdict':'valid','draft_contradicts_evidence':False},{'verdict':'unclear','draft_contradicts_evidence':False},
                {'verdict':'invalid','draft_contradicts_evidence':True},RuntimeError('incomplete_or_wrong_arbiter_model')]
        for doubt in doubts:
            calls=[]
            def judge(model,think,evidence,draft,issue,timeout):
                calls.append(model)
                if len(calls)==4:
                    if isinstance(doubt,Exception):raise doubt
                    return dict(doubt,rationale='Synthetic.')
                return {'verdict':'invalid','draft_contradicts_evidence':False,'rationale':'Synthetic.'}
            with self.subTest(doubt=str(doubt)),tempfile.TemporaryDirectory() as td:
                _,result,call=self.rejected_four_times(td,judge)
                self.assertIsInstance(result,ValueError);self.assertIn('personal_opinion_review_failed',str(result))
                self.assertFalse(S.review_overruled(Path(td)))
                self.assertEqual(call.call_count,4)

    def test_first_upheld_objection_stops_the_judges(self):
        with tempfile.TemporaryDirectory() as td:
            _,result,call=self.rejected_four_times(td,lambda *a,**k:{'verdict':'valid','draft_contradicts_evidence':False,'rationale':'Synthetic.'})
        self.assertIsInstance(result,ValueError);self.assertEqual(call.call_count,1)

    def test_exhausted_judge_time_upholds_without_calling(self):
        with tempfile.TemporaryDirectory() as td,patch.object(S,'arbiter_call') as judge:
            self.assertFalse(S.arbitrate({},{'opinion':'x'},['opinion: Synthetic objection.'],Path(td),budget=0))
            record=json.loads((Path(td)/'arbitration.json').read_text())
            self.assertFalse(S.arbitrate({},{'opinion':'x'},[],Path(td)))
        judge.assert_not_called()
        self.assertEqual({r['error_type'] for r in record['judgements']},{'arbiter_time_budget'})

    def test_no_reviewed_draft_means_no_arbitration(self):
        from contextlib import nullcontext
        bad={'research_checks':dict(CHECKS),'opinion':'Synthetic opinion that invents a 999% figure and so never reaches review.',
             'rules':[{'rule':i,'status':'not_established','assessment':'Synthetic evidence is not available for this rule.'} for i in range(1,8)]}
        with tempfile.TemporaryDirectory() as td,patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'c1_draft',return_value=json.dumps(bad)),patch.object(S.research,'structured_review') as reviewer,patch.object(S,'arbiter_call') as judge:
            (Path(td)/'arbitration.json').write_text(json.dumps({'overruled':True}))
            with self.assertRaisesRegex(ValueError,'personal_opinion_review_failed'):
                S.assess([],{},[],[],4,'Historical context.',self.source_rules(),Path(td))
            self.assertFalse(S.review_overruled(Path(td)))
        reviewer.assert_not_called();judge.assert_not_called()

    def refused_then_reviewed(self,td,drafts,reviews):
        from contextlib import nullcontext
        upheld={'verdict':'valid','draft_contradicts_evidence':True,'rationale':'Synthetic.'}
        with patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'c1_draft',side_effect=[json.dumps(d) for d in drafts]) as model,patch.object(S.research,'structured_review',side_effect=reviews) as reviewer,patch.object(S,'arbiter_call',return_value=upheld):
            try:result=S.assess([],{},[],[],4,'Historical context.',self.source_rules(),Path(td))
            except ValueError as exc:result=exc
        return result,model,reviewer

    def test_refusals_before_review_do_not_spend_review_attempts(self):
        # S724 sanitized regression of the 11-19/11-20 pattern: the numbers
        # guard refused drafts 1 and 3, so only two drafts were ever reviewed.
        good={'research_checks':dict(CHECKS),'opinion':'Synthetic private opinion with limited evidence and no transactions.',
              'rules':[{'rule':i,'status':'not_established','assessment':'Synthetic evidence is not available for this rule.'} for i in range(1,8)]}
        bad=dict(good,opinion='Synthetic draft that invents a 999% figure and is refused before review.')
        rejected=json.dumps({'passed':False,'issues':['opinion: Synthetic objection about the opinion.']})
        passed=json.dumps({'passed':True,'issues':[]})
        with tempfile.TemporaryDirectory() as td:
            result,model,reviewer=self.refused_then_reviewed(td,[bad,good,bad,good,good,good],[rejected,rejected,rejected,passed])
            checks=json.loads((Path(td)/'checks.json').read_text())
        self.assertEqual(result,good)
        self.assertEqual(model.call_count,6);self.assertEqual(reviewer.call_count,4)
        self.assertEqual([c.get('error_type','reviewed') for c in checks][:3],
                         ['financial_numbers_belong_in_canonical_table','reviewed','financial_numbers_belong_in_canonical_table'])

    def test_review_attempts_and_extra_drafts_stay_bounded(self):
        good={'research_checks':dict(CHECKS),'opinion':'Synthetic private opinion with limited evidence and no transactions.',
              'rules':[{'rule':i,'status':'not_established','assessment':'Synthetic evidence is not available for this rule.'} for i in range(1,8)]}
        bad=dict(good,opinion='Synthetic draft that invents a 999% figure and is refused before review.')
        rejected=json.dumps({'passed':False,'issues':['opinion: Synthetic objection about the opinion.']})
        with tempfile.TemporaryDirectory() as td:
            # Never more than six drafts, even when none reaches review.
            result,model,reviewer=self.refused_then_reviewed(td,[bad]*7,[])
            self.assertIn('personal_opinion_review_failed',str(result))
            self.assertEqual(model.call_count,6);self.assertEqual(reviewer.call_count,0)
        with tempfile.TemporaryDirectory() as td,patch.object(S,'EXTRA_DRAFT_AFTER',-1):
            # Past the time limit, the old four-draft loop is all that runs.
            result,model,reviewer=self.refused_then_reviewed(td,[bad,good,bad,good,good,good],[rejected]*4)
            self.assertIn('personal_opinion_review_failed',str(result))
            self.assertEqual(model.call_count,4);self.assertEqual(reviewer.call_count,2)

    def test_arbiter_uses_only_c1_loopback_and_named_models(self):
        import io
        response={'model':'qwen3.8:27b','done':True,'done_reason':'stop',
                  'message':{'content':'{"verdict":"invalid","draft_contradicts_evidence":false,"rationale":"Synthetic."}'}}
        def reply(*args,**kwargs):return io.BytesIO(json.dumps(response).encode())
        with patch.object(S.media,'token_count',return_value=100),patch.object(S.urllib.request,'urlopen',side_effect=reply) as request,patch('llm_budget.record_call'):
            self.assertEqual(S.arbiter_call('qwen3.8:27b',True,{},{},'opinion: x',60)['verdict'],'invalid')
            self.assertEqual(request.call_args.args[0].full_url,'http://127.0.0.1:11434/api/chat')
            for change in ({'done_reason':'length'},{'model':'other-model'},{'done':False}):
                bad=dict(response,**change)
                with patch.object(S.urllib.request,'urlopen',side_effect=lambda *a,**k:io.BytesIO(json.dumps(bad).encode())):
                    with self.assertRaisesRegex(RuntimeError,'incomplete_or_wrong_arbiter'):S.arbiter_call('qwen3.8:27b',True,{},{},'opinion: x',60)
            response['message']={'content':'{"verdict":"maybe","draft_contradicts_evidence":false,"rationale":"x"}'}
            with self.assertRaisesRegex(ValueError,'arbiter_schema_invalid'):S.arbiter_call('qwen3.8:27b',True,{},{},'opinion: x',60)

    def test_raw_candidate_precedes_unchallenged_field_preservation(self):
        from contextlib import nullcontext
        import copy
        first={'research_checks':dict(CHECKS),'opinion':'Synthetic opinion needing reconciliation with its supporting rule assessments.',
               'rules':[{'rule':i,'status':'not_established','assessment':'Original synthetic assessment with limited evidence.'} for i in range(1,8)]}
        revised=copy.deepcopy(first)
        revised['opinion']='Synthetic corrected opinion consistent with the updated source assessment.'
        revised['rules'][0]['assessment']='Reconciled synthetic assessment with the supplied source.'
        rejected=json.dumps({'passed':False,'issues':['opinion: The opinion and supporting assessment remain inconsistent.']})
        with tempfile.TemporaryDirectory() as td,patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'c1_draft',side_effect=[json.dumps(first),json.dumps(revised)]) as model,patch.object(S.research,'structured_review',side_effect=[rejected,json.dumps({'passed':True,'issues':[]})]) as reviewer:
            result=S.assess([],{},[],[],4,'Historical context.',self.source_rules(),Path(td))
            raw=json.loads((Path(td)/'candidate-raw-1.json').read_text())
            merged=json.loads((Path(td)/'candidate-1.json').read_text())
        self.assertEqual(model.call_count,2)
        self.assertEqual(result['opinion'],revised['opinion'])
        self.assertEqual(result['rules'],first['rules'])
        self.assertEqual(raw,revised)
        self.assertEqual(merged['rules'],first['rules'])
        reviewed=[json.loads(c.args[1])['draft'] for c in reviewer.call_args_list]
        self.assertEqual(reviewed[1]['rules'],first['rules'])
        self.assertEqual(reviewed[1],result)

    def test_quantity_repair_keeps_the_previous_semantic_review_findings(self):
        from contextlib import nullcontext
        good={'research_checks':dict(CHECKS),'opinion':'Synthetic private opinion with limited evidence and no transactions.',
              'rules':[{'rule':i,'status':'not_established','assessment':'Synthetic evidence is not available for this rule.'} for i in range(1,8)]}
        bad=dict(good,opinion='Synthetic correction mistakenly invents a 999% observation which must fail.')
        findings='opinion: The opinion must use the actual source tests.'
        reviews=[json.dumps({'passed':False,'issues':[findings]}),json.dumps({'passed':True,'issues':[]})]
        with tempfile.TemporaryDirectory() as td,patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'c1_draft',side_effect=[json.dumps(good),json.dumps(bad),json.dumps(good)]) as model,patch.object(S.research,'structured_review',side_effect=reviews) as reviewer:
            result=S.assess([],{},[],[],4,'Historical background.',self.source_rules(),Path(td))
        self.assertEqual(result,good);self.assertEqual(reviewer.call_count,2)
        self.assertIn(findings,model.call_args_list[2].args[1])
        self.assertIn('999%',model.call_args_list[2].args[1])

    def fixture(self,folder):
        raw=b'ticker,shares,avg_cost,price_at_export,value_at_export,weight_pct\nEXAMPLE,2,10,12,24,100\n'
        (folder/'holdings.csv').write_bytes(raw)
        (folder/'manifest.json').write_text(json.dumps({'sha256':hashlib.sha256(raw).hexdigest(),'source_mtime':time.time()-4*86400}))
        (folder/'sell-review-2026-10-09.md').write_text('Synthetic seven-rule instructions only.')
        (folder/'instructions.md').write_text('Synthetic private report; no brokerage action.')

    def test_stale_export_age_survives_copy(self):
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);self.fixture(folder)
            rows,manifest,age,*_=S.inputs(folder)
            self.assertEqual(len(rows),1);self.assertGreater(age,3)

    def test_changed_csv_requires_matching_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);self.fixture(folder);(folder/'holdings.csv').write_text('changed')
            with self.assertRaisesRegex(ValueError,'holdings_hash_mismatch'):S.inputs(folder)

    def test_blank_numeric_cells_remain_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);self.fixture(folder)
            raw=(folder/'holdings.csv').read_text().replace('EXAMPLE,2,10,12,24,100','EXAMPLE,,,12,24,')
            (folder/'holdings.csv').write_text(raw)
            manifest=json.loads((folder/'manifest.json').read_text());manifest['sha256']=hashlib.sha256(raw.encode()).hexdigest()
            (folder/'manifest.json').write_text(json.dumps(manifest))
            rows,*_=S.inputs(folder)
            self.assertIsNone(rows[0]['shares']);self.assertIsNone(rows[0]['avg_cost']);self.assertIsNone(rows[0]['weight_pct'])
            self.assertEqual(rows[0]['value_at_export'],'24')

    def test_invalid_import_preserves_last_usable_inputs(self):
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as td:
            home=Path(td);folder=home/'inputs';folder.mkdir();self.fixture(folder)
            before={p.name:p.read_bytes() for p in folder.iterdir()}
            raw='ticker,shares,avg_cost,price_at_export,value_at_export,weight_pct\nINVALID!,2,10,12,24,100\n'
            data={'files':{name:before[name].decode() for name in ('holdings.csv','sell-review-2026-10-09.md','instructions.md')},
                  'manifest':{'sha256':hashlib.sha256(raw.encode()).hexdigest(),'source_mtime':time.time()-86400}}
            data['files']['holdings.csv']=raw
            with patch.object(S.socket,'gethostname',return_value='cumulus1'),patch.object(S,'HOME',home),patch.object(S,'INPUTS',folder),patch.object(S.media,'lease',return_value=nullcontext()):
                with self.assertRaisesRegex(ValueError,'holding_symbol'):S.import_inputs(data)
            self.assertEqual(before,{p.name:p.read_bytes() for p in folder.iterdir()})

    def test_all_seven_rules_required(self):
        data={'research_checks':dict(CHECKS),'opinion':'Synthetic private opinion with clearly limited evidence and no transactions.',
              'rules':[{'rule':i,'status':'not_established','assessment':'No synthetic trigger evidence established.'} for i in range(1,8)]}
        self.assertEqual(len(S.validate(data,[])['rules']),7)
        data['rules'].pop()
        with self.assertRaisesRegex(ValueError,'seven_sell_rules_required'):S.validate(data,[])

    def test_model_cannot_recalculate_financial_numbers_in_opinion(self):
        data={'research_checks':dict(CHECKS),'opinion':'Synthetic dated export is 40% in one holding; this invented weight must be rejected.',
              'rules':[{'rule':i,'status':'not_established','assessment':'No synthetic evidence established.'} for i in range(1,8)]}
        with self.assertRaisesRegex(ValueError,'canonical_table'):S.validate(data,[])
        data['opinion']='Synthetic user rule defines a 40% threshold; no current outcome is established.'
        self.assertEqual(S.validate(data,[],'Synthetic rule threshold is 40%.'),data)

    def test_unoffered_source_refused(self):
        data={'research_checks':dict(CHECKS),'opinion':'Synthetic opinion with invented source https://example.com/not-offered and no transactions.',
              'rules':[{'rule':i,'status':'not_established','assessment':'No synthetic evidence established.'} for i in range(1,8)]}
        with self.assertRaisesRegex(ValueError,'opinion_unoffered_source'):S.validate(data,[])

    def test_confirmed_delivery_skips_all_private_processing(self):
        from contextlib import nullcontext
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);receipts=folder/'delivery';receipts.mkdir()
            (receipts/(S.datetime.now(S.NY).date().isoformat()+'.json')).write_text(json.dumps({'status':'sent'}))
            with patch.object(S.socket,'gethostname',return_value='cumulus1'),patch.object(S,'HOME',folder),patch.object(S.sender,'RECEIPTS',receipts),patch.object(S.media,'lease',return_value=nullcontext()),patch.object(S,'inputs') as inputs,patch.object(S.sender,'send_live') as send:
                result=S.run(True)
            self.assertEqual(result['status'],'already_sent');inputs.assert_not_called();send.assert_not_called()

if __name__=='__main__':unittest.main()
