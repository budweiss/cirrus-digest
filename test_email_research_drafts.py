"""Synthetic-only draft queue tests; no model, network, mailbox, or external sends."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import email_research_drafts as E
import research_deep as D
import client_research_agent as A

PACKET={'question':'How does the documented SQLite backup API work?',
        'requirements':['Documented backup behavior'], 'primary_domains':['sqlite.org'],
        'seed_urls':['https://sqlite.org/backup.html']}


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);(self.root/'config').mkdir()
        self.cfg=dict(mode='draft-only',host=E.host(),request_usd=2,daily_usd=5,lifetime_usd=5,
                      round_timeout_seconds=90,approvals={})
        self.approve()

    def approve(self,rid='request',source='source'):
        a=dict(PACKET,source_digest=source,privacy='PUBLIC_ONLY',approved_by='operator',
               basis='Synthetic public fixture, authorized test',expires_at=time.time()+3600,
               public_packet_digest=E.digest(PACKET))
        self.cfg['approvals'][rid]=a
        (self.root/E.CONFIG).write_text(json.dumps(self.cfg))

    def enqueue(self,rid='request',source='source'):
        return E.enqueue(self.root,self.cfg,rid,source)

    def path(self,rid='request'):
        return self.root/E.DIRECTORY/E.digest(rid)/'job.json'

    def test_no_approval_no_cloud_packet(self):
        j=self.enqueue('private','secret-hash')
        self.assertEqual(j['status'],'privacy_review');self.assertIsNone(j['packet'])
        with patch.object(E,'launch',side_effect=AssertionError('must not call')):
            self.assertEqual(E.work(self.root,self.cfg),'idle')

    def test_changed_approval_expired_and_missing_requirements_rejected(self):
        for change in ({'privacy':'LOCAL_ONLY'}, {'expires_at':0}, {'question':'different'},
                       {'approved_by':'model'}, {'source_digest':'changed'}):
            cfg=copy.deepcopy(self.cfg);cfg['approvals']['request'].update(change)
            with self.assertRaises(ValueError):E.approval(cfg,'request','source')
        cfg=copy.deepcopy(self.cfg);a=cfg['approvals']['request'];a['requirements']=[]
        a['public_packet_digest']=E.digest({k:a[k] for k in PACKET})
        with self.assertRaises(ValueError):E.approval(cfg,'request','source')

    def test_duplicate_enqueues_share_identity_and_budget(self):
        j=self.enqueue();self.assertEqual(self.enqueue()['created_at'],j['created_at'])
        self.assertEqual(E.reserve(self.root,self.cfg,j),2)
        self.assertEqual(E.reserve(self.root,self.cfg,j),2)
        self.assertEqual(A.Ledger(self.root).cost_since(0),2)

    def test_changed_request_is_not_reused(self):
        self.enqueue();self.assertEqual(self.enqueue(source='new')['status'],'superseded')

    def test_prior_email_cost_reduces_request_allowance(self):
        ledger=A.Ledger(self.root);ledger.start('request');ledger.finish('request','held',1.6,{})
        self.assertAlmostEqual(E.reserve(self.root,self.cfg,self.enqueue()),.4)

    def test_daily_and_lifetime_reservation_cap(self):
        for n,expected in [('request',2),('two',2),('three',1),('four',0)]:
            self.approve(n);self.assertEqual(E.reserve(self.root,self.cfg,self.enqueue(n)),expected)
        self.assertEqual(A.Ledger(self.root).cost_since(0),5)

    def test_unreconciled_legacy_fallback_blocks_additional_spend(self):
        ledger=A.Ledger(self.root);ledger.start('request')
        ledger.finish('request','stuck',.2,{'fallback':[{'provider':'example'}]})
        self.assertEqual(E.reserve(self.root,self.cfg,self.enqueue()),0)

    def test_rollover_does_not_bypass_daily_cap(self):
        j=self.enqueue();E.reserve(self.root,self.cfg,j)
        ledger=A.Ledger(self.root)
        with sqlite3.connect(ledger.path) as db:
            db.execute('UPDATE attempts SET started=?',(time.time()-90000,))
        ledger.start('other');ledger.finish('other','sent',4,{})
        self.assertEqual(E.reserve(self.root,self.cfg,j),0)

    def test_total_runtime_stops_before_another_call(self):
        j=self.enqueue();j['active_seconds']=3600;D.save_state(self.path(),j)
        self.assertEqual(E.work(self.root,self.cfg),'operational_failure')
        self.assertEqual(A.Ledger(self.root).cost_since(0),0)

    def test_fair_queue_gives_other_requests_a_turn(self):
        self.enqueue();self.approve('two');self.enqueue('two');seen=[]
        def pause(root,folder,timeout,fd):
            p=folder/'job.json';j=json.loads(p.read_text());seen.append(j['request_id'])
            j.update(status='queued',last_served=time.time());D.save_state(p,j);return 0
        E.work(self.root,self.cfg,pause);E.work(self.root,self.cfg,pause)
        self.assertEqual(len(set(seen)),2)

    def test_existing_email_cap_is_respected(self):
        (self.root/A.CONFIG).write_text(json.dumps(dict(mode='live',signoff='CUMULUS',clients={},daily_budget_usd=1)))
        self.assertEqual(E.reserve(self.root,self.cfg,self.enqueue()),1)
        self.assertTrue(A.over_limits(A.Ledger(self.root),A.load_config(self.root)))

    def test_timeout_is_held_without_replay_or_refund(self):
        self.enqueue();calls=[]
        def fail(*args):calls.append(args);return -1
        self.assertEqual(E.work(self.root,self.cfg,fail),'interrupted_review')
        self.assertEqual(E.work(self.root,self.cfg,fail),'idle')
        self.assertEqual(len(calls),1);self.assertEqual(A.Ledger(self.root).cost_since(0),2)

    def test_old_working_state_requires_review(self):
        j=self.enqueue();j['status']='working';D.save_state(self.path(),j)
        self.assertEqual(E.work(self.root,self.cfg),'idle')
        self.assertEqual(json.loads(self.path().read_text())['status'],'interrupted_review')

    def test_reapproval_cannot_rewrite_an_existing_checkpoint(self):
        j=self.enqueue();j['status']='privacy_review';D.save_state(self.path(),j)
        D.save_state(self.path().with_name('state.json'),{'question':'old public brief'})
        self.cfg['approvals']['request']['question']='new public brief'
        a=self.cfg['approvals']['request'];a['public_packet_digest']=E.digest({k:a[k] for k in PACKET})
        self.assertEqual(self.enqueue()['status'],'privacy_review')
        self.assertEqual(self.enqueue()['packet']['question'],PACKET['question'])

    def test_revoked_approval_prevents_worker(self):
        self.enqueue();self.cfg['approvals']={}
        self.assertEqual(E.work(self.root,self.cfg),'privacy_review')
        self.assertEqual(A.Ledger(self.root).cost_since(0),0)

    def test_lock_released_after_exception(self):
        p=self.root/'test.lock'
        with self.assertRaises(RuntimeError):
            with E.lock(p):raise RuntimeError()
        with E.lock(p):pass

    def test_lock_prevents_overlap(self):
        p=self.root/E.DIRECTORY/'worker.lock'
        with E.lock(p):
            with self.assertRaises(BlockingIOError):E.work(self.root,self.cfg)

    def test_dispatch_is_inert_without_config_and_never_waits(self):
        (self.root/E.CONFIG).unlink()
        with patch.object(E.subprocess,'Popen') as spawn:
            self.assertFalse(E.dispatch(self.root));spawn.assert_not_called()
            (self.root/E.CONFIG).write_text(json.dumps(self.cfg))
            self.assertTrue(E.dispatch(self.root));spawn.assert_called_once()
            self.assertIn('tick',spawn.call_args.args[0])
            self.assertTrue(spawn.call_args.kwargs['start_new_session'])
            spawn.return_value.wait.assert_not_called()

    def test_timeout_kills_isolated_child_process(self):
        script=self.root/'sleep_worker.py'
        script.write_text('import time\ntime.sleep(30)\n')
        with E.lock(self.root/'lease') as fd, patch.object(E,'__file__',str(script)):
            started=time.monotonic()
            self.assertEqual(E.launch(self.root,self.root,.1,fd),-1)
            self.assertLess(time.monotonic()-started,3)

    def test_tick_observes_without_automatic_research_by_default(self):
        with patch.object(E,'observe',return_value=0) as observe, patch.object(E,'work') as work:
            E.main(['tick','--root',str(self.root)])
            observe.assert_called_once();work.assert_not_called()
            self.assertEqual(json.loads((self.root/E.DIRECTORY/'last-scan.json').read_text())['status'],'ok')

    def test_observer_failure_has_metadata_receipt_and_nonzero_exit(self):
        with patch.object(E,'observe',side_effect=RuntimeError('private text must not escape')):
            self.assertEqual(E.main(['tick','--root',str(self.root)]),2)
        receipt=(self.root/E.DIRECTORY/'last-scan.json').read_text()
        self.assertIn('RuntimeError',receipt);self.assertNotIn('private text',receipt)

    def test_no_sending_configuration_exists(self):
        self.cfg['mode']='live';(self.root/E.CONFIG).write_text(json.dumps(self.cfg))
        with self.assertRaises(ValueError):E.config(self.root)
        import ast
        tree=ast.parse(Path(E.__file__).read_text())
        names={n.name for n in ast.walk(tree) if isinstance(n,ast.alias)}
        self.assertFalse(names & {'mailer','smtplib','task_solver'})

    def test_draft_keeps_exact_verified_facts_but_no_recommendation(self):
        state=D.new_state('public question',['Documented backup behavior'])
        state['rounds']=[{}]
        record={'comparison':[{'requirement':'Documented backup behavior','option':'SQLite',
                    'status':'UNCHECKED','evidence':[{'text':'Copies pages incrementally.',
                    'sources':['https://sqlite.org/backup.html']}]}]}
        D.remember_checked(state,json.dumps(record))
        state['stop_reason']='no_new_evidence'
        status,text=E.draft(state)
        self.assertEqual(status,'partial_draft');self.assertIn('Copies pages incrementally.',text)
        self.assertIn('UNCHECKED',text);self.assertIn('NOT SENT',text)
        D.remember_checked(state,json.dumps({'comparison':[]}))
        self.assertEqual(len(state['verified_facts']),1)

    def test_success_exit_is_not_a_verified_answer(self):
        s=D.new_state('public question',['requirement'])
        for reason in ('round_limit','budget','no_new_evidence','requirements_assessed'):
            s['stop_reason']=reason
            self.assertEqual(E.draft(s)[0],'inconclusive')
        s['stop_reason']='call_failed';self.assertEqual(E.draft(s)[0],'operational_failure')

    def test_complete_requires_checked_rows(self):
        s=D.new_state('public question',['requirement']);s['rounds']=[{}]
        D.remember_checked(s,json.dumps({'comparison':[{'requirement':'requirement','option':'A','status':'supported',
            'evidence':[{'text':'Fact.','sources':['https://example.org']}]}]}))
        s['stop_reason']='requirements_assessed';self.assertEqual(E.draft(s)[0],'complete_draft')

    def test_parameter_value_excerpt_retains_the_answer_after_default_case(self):
        text=('Python JSON output strings Unicode module. '*80 +
              'ensure_ascii=True by default. Output strings contain ASCII. '*20 +
              'ensure_ascii parameter: True escapes non-ASCII characters. '
              'If False, Unicode characters remain unchanged except required JSON escapes. '+
              'More unrelated options. '*100)
        result=D.relevant_excerpt(text,'json.dumps ensure_ascii=False output non-ASCII characters')
        self.assertIn('If False, Unicode characters remain unchanged',result)
        self.assertIn(result,text)
        self.assertLessEqual(len(result.encode()),1000)

    def test_optional_model_caveats_do_not_expand_original_scope(self):
        state=D.new_state('Does this API preserve Unicode?',['Preserves Unicode'])
        state['report']='| Preserves Unicode | API | UNCHECKED | missing |\n## WHAT I DID NOT CHECK\n- Historical releases and custom plugins'
        rows,angles=D.scoped_gaps(state)
        self.assertEqual(rows,['Required evidence: Preserves Unicode'])
        self.assertEqual(angles,[])

    def citation_case(self):
        raw={'comparison':[{'requirement':'Local search','option':'Server','status':'supported',
             'evidence':[{'text':'Local search works.','sources':['https://a.test','https://b.test']}]}]}
        review={'checks':[{'unit':{'id':'row-0-0','claim':'Local search works.',
                  'sources':[{'url':'https://a.test'},{'url':'https://b.test'}]},
                  'review':{'verdict':'unsure'}}],
                'witness_reviews':[{'row-0-0':[{'source':'https://a.test','relation':'entails'},
                                              {'source':'https://b.test','relation':'insufficient'}]}]}
        return raw,review

    def test_only_independently_insufficient_citations_can_be_trimmed(self):
        raw,review=self.citation_case()
        fixed,repairs=D.trim_insufficient_citations(json.dumps(raw),review)
        claim=json.loads(fixed)['comparison'][0]['evidence'][0]
        self.assertEqual(claim['sources'],['https://a.test'])
        self.assertEqual(claim['text'],'Local search works.');self.assertEqual(len(repairs),1)
        self.assertEqual(raw['comparison'][0]['evidence'][0]['sources'],['https://a.test','https://b.test'])

    def test_conflicts_missing_votes_and_unknown_sources_cannot_be_trimmed(self):
        for problem in ('contradiction','missing','unknown','no_support'):
            raw,review=self.citation_case();votes=review['witness_reviews'][0]['row-0-0']
            if problem=='contradiction':votes[1]['relation']='contradicts'
            if problem=='missing':votes.pop()
            if problem=='unknown':review['checks'][0]['unit']['missing_sources']=['https://x.test']
            if problem=='no_support':votes[0]['relation']='insufficient'
            _,repairs=D.trim_insufficient_citations(json.dumps(raw),review)
            self.assertEqual(repairs,[])

    def test_repaired_citations_must_pass_full_checker_again(self):
        raw,review=self.citation_case();state={'rounds':[{}]}
        calls=[]
        def verify(value,*args):
            calls.append(json.loads(value));state.setdefault('support_reviews',[]).append(review)
            return json.dumps({'comparison':[],'stage':'first' if len(calls)==1 else 'second'})
        with patch('research_support.verify',side_effect=verify),patch('research_task.render_synthesis'):
            result=D.checked_with_citation_repair(json.dumps(raw),{},'Q',[],state)
            self.assertEqual(json.loads(result)['stage'],'second')
            self.assertEqual(len(calls),2)
            self.assertEqual(calls[1]['comparison'][0]['evidence'][0]['sources'],['https://a.test'])
            D.checked_with_citation_repair(json.dumps(raw),{},'Q',[],state)
            self.assertEqual(len(calls),3)  # one repair per investigation, not per round

    def test_source_ranking_and_stable_requirements(self):
        self.assertEqual(D.rank_sources([],['https://blog.test/a','https://sqlite.org/b'],['sqlite.org'])[0],
                         'https://sqlite.org/b')
        a=D.new_state('Question',['First requirement','Second requirement'])
        b=D.new_state('Question',['Second requirement','First requirement'])
        self.assertEqual(D.requirement_ids(a)[0],D.requirement_ids(b)[1])

    def test_one_round_checkpoint_can_continue_without_reset(self):
        s=D.new_state('public question',['Unmet']);plans=iter(['first question','different topic','third angle'])
        def plan(*_):return [next(plans)]
        def gather(q):return ([{'url':'https://example.org/'+q,'text':q}],None)
        report='| Requirement | Option | Status | Evidence |\n| Unmet | A | UNCHECKED | missing |'
        D.run(s,plan,gather,lambda *_:report,lambda:0,round_quota=1)
        self.assertEqual(s['stop_reason'],'paused');session=s['session']
        s['stop_reason']=None;D.run(s,plan,gather,lambda *_:report,lambda:0,round_quota=1)
        self.assertEqual(len(s['rounds']),2);self.assertEqual(s['session'],session);self.assertEqual(s['searches'],2)

    def test_same_page_new_section_counts_as_evidence(self):
        s=D.new_state('public question',['Unmet']);plans=iter(['backup','recovery'])
        def gather(q):return ([{'url':'https://sqlite.org/doc','text':q+' instructions'}],None)
        def plan(*_):return [next(plans)]
        report='| Unmet | A | UNCHECKED | missing |'
        D.run(s,plan,gather,lambda *_:report,lambda:0,round_quota=1)
        s['stop_reason']=None;D.run(s,plan,gather,lambda *_:report,lambda:0,round_quota=1)
        text=next(iter(s['findings'].values()))[0]['text']
        self.assertIn('backup instructions',text);self.assertIn('recovery instructions',text)
        self.assertEqual(s['rounds'][1]['new_evidence_count'],1)

    def test_real_intake_capture_to_private_hold_then_approved_queue(self):
        from test_client_research_agent import Agent, CFG
        from conversation_memory import Memory
        fixture=Agent();fixture.root=self.root
        turn_id,_=fixture.held(question=PACKET['question'])
        (self.root/A.CONFIG).write_text(json.dumps(CFG))
        before=fixture.state()
        self.assertEqual(E.observe(self.root,self.cfg),1)
        p=next((self.root/E.DIRECTORY).glob('*/job.json'))
        j=json.loads(p.read_text())
        self.assertEqual(j['status'],'privacy_review')
        self.approve(j['request_id'],j['source_digest'])
        E.observe(self.root,self.cfg)
        self.assertEqual(json.loads(p.read_text())['status'],'queued')
        self.assertEqual(fixture.state(),before)
        self.assertEqual(Memory(self.root).get(turn_id)['state'],'needs_review')

    def test_already_answered_email_cannot_start_research(self):
        from test_client_research_agent import Agent, CFG
        from conversation_memory import Memory
        fixture=Agent();fixture.root=self.root
        turn_id,_=fixture.held(question=PACKET['question'])
        (self.root/A.CONFIG).write_text(json.dumps(CFG));E.observe(self.root,self.cfg)
        p=next((self.root/E.DIRECTORY).glob('*/job.json'));j=json.loads(p.read_text())
        self.approve(j['request_id'],j['source_digest']);E.observe(self.root,self.cfg)
        Memory(self.root).update(turn_id,state='answered')
        self.assertEqual(E.work(self.root,self.cfg),'superseded')
        self.assertEqual(A.Ledger(self.root).cost_since(0),0)

    def test_child_draft_round_trip_and_safe_resume(self):
        self.enqueue()
        def run_child(root,folder,timeout,fd):
            plan=lambda *_:['public source question']
            gather=lambda *_:([{'url':'https://sqlite.org/backup.html','text':'Exact fact.'}],None)
            def synth(*_):
                return '| Documented backup behavior | SQLite | UNCHECKED | missing |'
            from contextlib import contextmanager
            @contextmanager
            def adapters(state):yield plan,gather,synth,lambda:0
            with patch.object(D,'live_adapters',adapters):E.child(root,folder)
            return 0
        self.assertEqual(E.work(self.root,self.cfg,run_child),'queued')
        self.assertTrue(self.path().with_name('draft.txt').exists())
        self.assertEqual(E.work(self.root,self.cfg,run_child),'inconclusive')
        self.assertEqual(A.Ledger(self.root).cost_since(0),2)
        self.assertEqual(os.stat(self.path()).st_mode & 0o777,0o600)

if __name__=='__main__':unittest.main()
