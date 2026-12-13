import copy,json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import research_deep as D

UNCHECKED='## Comparison\n\n| Requirement | Option | Status | Evidence |\n|---|---|---|---|\n| Constraint | Choice | UNCHECKED | Missing source UNSOURCED |\n\n## WHAT I DID NOT CHECK\n\n- What source could establish this? UNSOURCED\n'
CLEAR=UNCHECKED.replace('UNCHECKED |','supported |').replace('Missing source UNSOURCED', 'Source fact <https://example.org/source>')

class DeepTests(unittest.TestCase):
    def test_excerpt_finds_relevant_section_beyond_faq_opening(self):
        body=('Community support and getting help. '*100 +
              'Offline backup recovery permissions maintenance require local storage. '*12)
        excerpt=D.relevant_excerpt(body,'offline backup recovery permissions maintenance')
        self.assertIn('Offline backup recovery permissions maintenance',excerpt)
        self.assertIn(excerpt,body)
        self.assertLessEqual(len(excerpt.encode()),1000)

    def test_excerpt_preserves_short_text_and_unicode_bound(self):
        self.assertEqual(D.relevant_excerpt('Exact short source','source'),'Exact short source')
        body=('évidence '*300)+'offline backup recovery'
        excerpt=D.relevant_excerpt(body,'offline backup recovery')
        self.assertIn('offline backup recovery',excerpt)
        self.assertLessEqual(len(excerpt.encode()),1000)

    def test_synthesis_headroom_keeps_requirements_and_restores_caller(self):
        import research_task as R, llm_budget as B
        state=D.new_state('Original public question',['Hard requirement'])
        state['uncertain_cost_reserve_usd']=1.25
        def synth(q,reqs,findings,creds):
            self.assertIn('Original public question',q)
            self.assertEqual(reqs,['Hard requirement'])
            return R._council('unchanged system','evidence',creds,
                              task='research:synthesise',max_tokens=8000)
        import sys, types
        with patch.dict(sys.modules, {'cirrus_daily':types.ModuleType('cirrus_daily')}), \
             patch.object(R,'_creds',return_value={}), patch.object(B,'resolve',
             return_value=({'caps_usd':{'per_session':50}},'test','/tmp/test-ledger')), \
             patch.object(R,'synthesise',side_effect=synth), \
             patch.object(R,'_council',return_value=({},'report')) as council, \
             patch('research_support.verify',return_value='{"comparison": []}'), \
             patch.object(R,'render_synthesis',return_value='report'):
            with D.live_adapters(state) as adapters:
                self.assertEqual(adapters[2](state['question'],state['requirements'],{}),'report')
            self.assertEqual(council.call_args.kwargs['max_tokens'],32000)
            self.assertEqual(council.call_args.args[2]['anthropic_timeout'],600)
            self.assertAlmostEqual(council.call_args.args[2]['llm_budget']['per_session_usd'],48.60)
            self.assertIs(R._council,council)

    def test_empty_followups_reuse_last_assessment_without_paid_rewrite(self):
        s=D.new_state('Question?',['Constraint']);calls,a=self.setup_adapters(s)
        def gather(q):
            return a[1](q) if len(s['rounds'])==1 else ([],None)
        D.run(s,a[0],gather,a[2],a[3])
        self.assertEqual(calls['synth'],1)
        self.assertEqual(s['report_round'],1)
        self.assertEqual(s['stop_reason'],'no_new_evidence')
        self.assertEqual(s['rounds'][-1]['assessment_reused_from_round'],1)

    def test_exhausted_search_allowance_stops_before_paid_planning(self):
        s=D.new_state('Question?',['Constraint']);s['searches']=s['max_searches']
        calls,a=self.setup_adapters(s);D.run(s,*a)
        self.assertEqual(calls['plan'],0);self.assertEqual(calls['synth'],0)
        self.assertEqual(s['stop_reason'],'search_limit')

    def test_format_retry_is_bounded_and_does_not_accept_rejected_output(self):
        import sys,types,research_task as R,llm_budget as B
        state=D.new_state('Public question',['Constraint'])
        seen=[]
        def synth(q,reqs,findings,creds):
            seen.append(q)
            if len(seen)==1:raise ValueError('invalid research synthesis citation structure')
            R._council('system','evidence',creds,task='research:synthesise')
            return {},'valid report'
        with patch.dict(sys.modules,{'cirrus_daily':types.ModuleType('cirrus_daily')}), \
             patch.object(R,'_creds',return_value={}), \
             patch.object(B,'resolve',return_value=({'caps_usd':{'per_session':50}},'test','/tmp/test-ledger')), \
             patch.object(R,'synthesise',side_effect=synth), \
             patch.object(R,'_council',return_value=({},'raw')), \
             patch('research_support.verify',return_value='{"comparison": []}'), \
             patch.object(R,'render_synthesis',return_value='valid report'):
            with D.live_adapters(state) as a:
                self.assertEqual(a[2]('Public question',['Constraint'],{}),'valid report')
            self.assertEqual(state['format_repair_attempts'],1)
            self.assertIn('previous response failed',seen[1])
        with patch.dict(sys.modules,{'cirrus_daily':types.ModuleType('cirrus_daily')}), \
             patch.object(R,'_creds',return_value={}), \
             patch.object(B,'resolve',return_value=({'caps_usd':{'per_session':50}},'test','/tmp/test-ledger')), \
             patch.object(R,'synthesise',side_effect=ValueError('invalid research synthesis citation structure')) as call:
            with D.live_adapters(state) as a:
                with self.assertRaises(ValueError):a[2]('Public question',['Constraint'],{})
                self.assertEqual(call.call_count,2)
                with self.assertRaises(ValueError):a[2]('Public question',['Constraint'],{})
                self.assertEqual(call.call_count,3)
            self.assertEqual(state['format_repair_attempts'],2)

    def test_planning_retry_preserves_validator_and_is_bounded(self):
        import sys,types,contextlib,research_task as R,llm_budget as B,llm_providers as L,knowledge_freshness as K
        state=D.new_state('Public question',['Constraint'])
        good=json.dumps({'subquestions':['Useful public search'],'success_looks_like':R.PLANNING_SUCCESS})
        seen=[]
        def decompose(q,reqs,creds):
            if q=='Q':
                R._council('system','user',creds,task='research:decompose',max_tokens=1500)
                return ['Q'],'unused'
            seen.append(q)
            raw=L.call('anthropic','system',q,creds,task='research:decompose')
            if not R._valid_decomposition(raw):raise L.ProviderError('selected model returned unusable output')
            return json.loads(raw)['subquestions'],R.PLANNING_SUCCESS
        with tempfile.TemporaryDirectory() as tmp,contextlib.ExitStack() as stack:
            root=Path(tmp);(root/'config').mkdir()
            (root/'config/model_capabilities.json').write_text(json.dumps({'projects':{'foundation:research:decompose':{'max_user_bytes':16000,'max_cost_usd':.1,'evaluations':[{'approved':True,'id':'anthropic','model':'model','usable_input_tokens':100000}]}}}))
            stack.enter_context(patch.dict(sys.modules,{'cirrus_daily':types.ModuleType('cirrus_daily')}))
            for obj,name,kw in [(R,'__file__',{'new':str(root/'research_task.py')}),(R,'_creds',{'return_value':{}}),(B,'resolve',{'return_value':({'caps_usd':{'per_session':50}},'test','/tmp/test-ledger')}),(L,'configured_model',{'return_value':'model'}),(L,'_anthropic_extra',{'return_value':{}}),(B,'cost_usd',{'return_value':0}),(K,'apply',{'side_effect':lambda s,m:s}),(R,'decompose',{'side_effect':decompose})]:
                stack.enter_context(patch.object(obj,name,**kw))
            call=stack.enter_context(patch.object(L,'call',side_effect=['{}',good,'{}','{}','{}']))
            with D.live_adapters(state) as a:
                self.assertEqual(a[0]('Public question',['Constraint']),['Useful public search'])
                self.assertEqual(state['planning_repair_attempts'],1)
                self.assertEqual([x['format_valid'] for x in state['planning_receipts']],[False,True])
                self.assertIn('Copy success_looks_like exactly',seen[1])
                self.assertIs(L.call,call)
                with self.assertRaises(L.ProviderError):a[0]('Public question',['Constraint'])
                self.assertEqual(state['planning_repair_attempts'],2)
                with self.assertRaises(L.ProviderError):a[0]('Public question',['Constraint'])
                self.assertEqual(call.call_count,5)
                with patch.object(R,'decompose',side_effect=lambda q,r,c: decompose(q,r,c) if q=='Q' else (_ for _ in ()).throw(L.ProviderError('admission failed'))):
                    with self.assertRaises(L.ProviderError):a[0]('Public question',['Constraint'])
                self.assertEqual(call.call_count,5)
                self.assertIs(L.call,call)

    def setup_adapters(self,state,report=UNCHECKED):
        calls={'plan':0,'gather':0,'synth':0}
        def plan(q,r):
            calls['plan']+=1
            return ['Topic %d distinctive evidence %s'%(calls['plan'],'x'*calls['plan'])]
        def gather(q):
            calls['gather']+=1
            n=calls['gather']
            return [{'url':'https://example.org/%s'%n,'text':'New primary evidence %s'%n}],None
        def synth(*args):calls['synth']+=1;return report
        return calls,(plan,gather,synth,lambda:0.)

    def test_ten_rounds_stop_and_offer_bounded_continuation(self):
        s=D.new_state('Question?',['Constraint']);calls,adapters=self.setup_adapters(s)
        D.run(s,*adapters)
        self.assertEqual(len(s['rounds']),10);self.assertEqual(s['stop_reason'],'round_limit')
        self.assertTrue(s['continuation']['approval_required']);self.assertFalse(s['continuation']['promising'])
        with self.assertRaises(ValueError):D.run(s,*adapters)
        session=s['session'];D.approve_extension(s,2);D.run(s,*adapters)
        self.assertEqual(len(s['rounds']),12);self.assertEqual(s['session'],session);self.assertEqual(s['searches'],12)

    def test_continuation_recommendation_requires_real_gap_progress(self):
        s=D.new_state('Q',['Constraint']);calls,a=self.setup_adapters(s)
        def synth(*args):
            extra='\n| Another requirement | Choice | UNCHECKED | Nothing supplied UNSOURCED |\n'
            return (CLEAR if len(s['rounds'])==10 else UNCHECKED)+extra
        D.run(s,a[0],a[1],synth,a[3])
        self.assertEqual(s['stop_reason'],'round_limit')
        self.assertTrue(s['continuation']['request_more'])
        self.assertEqual(s['continuation']['resolved_recently'], [('constraint','choice')])

    def test_two_empty_rounds_stop_without_claiming_no_evidence_exists(self):
        s=D.new_state('Question?',['Constraint']);calls,a=self.setup_adapters(s)
        D.run(s,a[0],lambda q:([],None),a[2],a[3])
        self.assertEqual(s['stop_reason'],'no_new_evidence');self.assertEqual(len(s['rounds']),2)
        self.assertIn('UNCHECKED',s['report'])

    def test_repeated_questions_are_not_searched_again(self):
        s=D.new_state('Question?',['Constraint']);calls,a=self.setup_adapters(s)
        D.run(s,lambda q,r:['What is the evidence?'],a[1],a[2],a[3])
        self.assertEqual(s['stop_reason'],'repeated_questions');self.assertEqual(calls['gather'],1)

    def test_duplicate_content_is_not_counted_as_progress(self):
        s=D.new_state('Question?',['Constraint']);calls,a=self.setup_adapters(s)
        def gather(q):return [{'url':'https://example.org/'+str(len(s['asked'])),'text':'Same syndicated content'}],None
        D.run(s,a[0],gather,a[2],a[3]);self.assertEqual(len(s['rounds']),3)
        self.assertEqual(s['stop_reason'],'no_new_evidence')

    def test_known_requirement_can_stop_early(self):
        s=D.new_state('Question?',['Constraint']);calls,a=self.setup_adapters(s,CLEAR)
        D.run(s,*a);self.assertEqual(s['stop_reason'],'requirements_assessed');self.assertEqual(len(s['rounds']),1)

    def test_missing_requirement_must_not_look_resolved(self):
        s=D.new_state('Question?',['Entirely different requirement']);calls,a=self.setup_adapters(s,CLEAR)
        D.run(s,*a);self.assertNotEqual(s['stop_reason'],'requirements_assessed')

    def test_total_budget_stops_before_another_call(self):
        s=D.new_state('Question?',['Constraint']);calls,a=self.setup_adapters(s)
        D.run(s,*a[:3],lambda:50.)
        self.assertEqual(calls['plan'],0);self.assertEqual(s['stop_reason'],'budget')

    def test_failure_checkpoints_and_retains_last_complete_report(self):
        s=D.new_state('Question?',['Constraint']);calls,a=self.setup_adapters(s);saved=[]
        def plan(q,r):
            if len(s['rounds'])==2:raise RuntimeError('deliberately not exported')
            return a[0](q,r)
        D.run(s,plan,*a[1:],checkpoint=lambda x:saved.append(copy.deepcopy(x)))
        self.assertEqual(s['stop_reason'],'call_failed');self.assertEqual(s['report_round'],1)
        self.assertEqual(saved[-1]['stop_reason'],'call_failed')
        self.assertNotIn('deliberately not exported',json.dumps(saved))

    def test_followup_is_driven_by_saved_gaps(self):
        s=D.new_state('Original brief',['Constraint'],rounds=2);calls,a=self.setup_adapters(s);prompts=[]
        def plan(q,r):prompts.append(q);return a[0](q,r)
        D.run(s,plan,*a[1:]);self.assertIn('Required evidence: Constraint',prompts[1]);self.assertIn('Original brief',prompts[1])
        self.assertNotIn('What source could establish this?',prompts[1])

    def test_per_round_fanout_is_bounded(self):
        s=D.new_state('Question?',['Constraint'],rounds=1,questions=3);calls,a=self.setup_adapters(s)
        D.run(s,lambda q,r:['one alpha','two beta','three gamma','four delta'],*a[1:]);self.assertEqual(calls['gather'],3)

    def test_limits_and_resume_keep_budget(self):
        for kwargs in ({'rounds':11},{'budget':51},{'questions':7}):
            with self.assertRaises(ValueError):D.new_state('Q',[],**kwargs)
        s=D.new_state('Q',[]);s['stop_reason']='round_limit';session=s['session'];D.approve_extension(s,3)
        self.assertEqual(s['budget_usd'],50);self.assertEqual(s['session'],session)
        with self.assertRaises(ValueError):D.approve_extension(s,3)

    def test_save_is_atomic_and_private(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'state.json';s=D.new_state('Q',[]);D.save_state(p,s)
            self.assertEqual(json.loads(p.read_text()),s);self.assertEqual(p.stat().st_mode&0o777,0o600)

    def test_private_and_credential_urls_are_refused_before_fetch(self):
        with patch('urllib.request.build_opener') as op:
            for url in ['http://example.org/','https://u:p@example.org/','https://example.org/?token=x']:
                with self.assertRaises(ValueError):D.public_page(url)
            with patch('socket.getaddrinfo',return_value=[(2,1,6,'',('127.0.0.1',443))]):
                with self.assertRaises(ValueError):D.public_page('https://example.org/')
            op.assert_not_called()

    def test_live_adapters_preserve_session_and_search_reserve(self):
        import sys, types
        from contextlib import ExitStack
        state=D.new_state('Q',['Constraint'])
        captured=[]
        ensemble=types.SimpleNamespace(best_answer=lambda *a,**kw: captured.append(kw) or ({},'ok'))
        budget=types.SimpleNamespace(resolve=lambda *a: ({'caps_usd':{'per_session':100}},'c1','/fake/ledger'), session_spent=lambda *a:7.)
        def decompose(q,reqs,creds):
            ensemble.best_answer('sys','user',creds,task='research:decompose')
            captured.append(creds);return ['query'],'success'
        research=types.SimpleNamespace(__file__='/app/research_task.py',_creds=lambda:{},decompose=decompose,synthesise=lambda *a:({},'report'))
        modules={'ensemble':ensemble,'llm_budget':budget,'research_task':research,
                 'cirrus_daily':types.SimpleNamespace(brave_search=lambda *a,**kw:[]),
                 'knowledge_freshness':types.SimpleNamespace(fetched_source=lambda *a:{})}
        with patch.dict(sys.modules,modules):
            with D.live_adapters(state) as a:
                ensemble.best_answer('sys','user',{},task='research:decompose');self.assertEqual(a[3](),7.)
            self.assertEqual(captured[0]['session_id'],state['session'])
            self.assertEqual(state['max_searches']*D.SEARCH_USD,.15)
            state['budget_host']='another-machine'
            with self.assertRaises(ValueError):
                with D.live_adapters(state): pass

    def test_followup_context_remains_valid_json_when_large(self):
        state=D.new_state('Q',['Constraint'],rounds=2);calls,a=self.setup_adapters(state)
        large=UNCHECKED+'\n'+(' - padding '*10000)
        prompts=[]
        def plan(q,r): prompts.append(q);return a[0](q,r)
        D.run(state,plan,a[1],lambda *args:large,a[3])
        data=prompts[1].split('verified facts:\n',1)[1]
        self.assertIsInstance(json.loads(data),dict);self.assertLess(len(data.encode()),6500)

    def test_compaction_preserves_original_brief_and_target_gap(self):
        s=D.new_state('Original public question',['Constraint']);s['report']=UNCHECKED;s['rounds']=[{}]
        fitted=D.fit_followup(s,'Original public question '+('padding '*2000),s['requirements'],600)
        self.assertIn('Original public question',fitted);self.assertIn('Unresolved: Constraint',fitted)
        self.assertLess(len(fitted.encode()),600)
        self.assertTrue(s['rounds'][-1]['planning_context']['full_evidence_retained_in_checkpoint'])
        s['question']='too long '*200
        with self.assertRaises(D.PlanningBriefTooLarge):D.fit_followup(s,s['question'],s['requirements'],600)

    def test_real_cli_writes_checkpoint_report_and_trail(self):
        import contextlib,io
        @contextlib.contextmanager
        def adapters(state):
            calls,a=self.setup_adapters(state)
            yield a
        with tempfile.TemporaryDirectory() as td:
            brief=Path(td)/'brief.md';brief.write_text('Public question\n- Constraint\n')
            sink=io.StringIO()
            with patch.object(D,'live_adapters',adapters),contextlib.redirect_stdout(sink):
                rc=D.main(['--public-brief',str(brief),'--rounds','2','--max-usd','5','--output',td])
            self.assertEqual(rc,0)
            receipt=json.loads(sink.getvalue());state=json.loads(Path(receipt['checkpoint']).read_text())
            report=Path(receipt['report']).read_text()
            self.assertEqual(state['stop_reason'],'round_limit');self.assertEqual(len(state['rounds']),2)
            self.assertIn('Question:',report);self.assertIn('https://example.org/',report)
            self.assertEqual(Path(receipt['checkpoint']).stat().st_mode&0o777,0o600)
            import fcntl
            with Path(receipt['checkpoint']).with_suffix('.lock').open('r+') as lease:
                fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def test_resume_requires_explicit_extra_rounds(self):
        with self.assertRaises(SystemExit):D.main(['--resume','unused.json','--dry-run'])

if __name__=='__main__':unittest.main()
