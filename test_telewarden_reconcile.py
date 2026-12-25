import contextlib
import copy
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import job_status
import telewarden as tw
import telewarden_reconcile as r
import telewarden_worker as worker

class ReconcileTests(unittest.TestCase):
    def case(self, **kw):
        return dict({'id':'fixture','job':'stockdiscovery','source':'cirrus','status':'needs-buddy',
                     'private':True,'last':100,'history':[]},**kw)
    def run_case(self,c,data,now=200):
        r.apply({'fixture':c},data,now,tw._epoch,held=tw.session_held)
    def test_exact_success_closes_private_job_without_contents(self):
        c=self.case();self.run_case(c,{'cirrus':{'stockdiscovery':{'ok':True,'last_run':150}}})
        self.assertEqual(c['status'],'verified');self.assertEqual(c['fixed_at'],150)
        self.assertNotIn('sample',c)
    def test_no_closure_on_failure_stale_missing_future_or_wrong_host(self):
        for data in ({},{'cirrus':{'stockdiscovery':{'ok':False,'last_run':150}}},
                     {'cirrus':{'stockdiscovery':{'ok':True,'last_run':99}}},
                     {'cirrus':{'stockdiscovery':{'ok':True,'last_run':201}}},
                     {'cumulus1':{'stockdiscovery':{'ok':True,'last_run':150}}}):
            c=self.case();before=copy.deepcopy(c);self.run_case(c,data);self.assertEqual(c,before)
    def test_active_owner_and_unrelated_cases_untouched(self):
        data={'cirrus':{'stockdiscovery':{'ok':True,'last_run':150}}}
        for c in (self.case(worker_lease={'until':300}),self.case(job='stock_schedule'),
                  self.case(job='client_request'),self.case(job='vendor_mail_watch'),self.case(status='fixing')):
            before=copy.deepcopy(c);self.run_case(c,data);self.assertEqual(c,before)
    def test_job_digest_requires_explicit_match(self):
        c=self.case(job='jobs_check',private=False,sample='⚠️ stockdiscovery: 2026-12-13T09:00 FAILED')
        self.assertEqual(r.job_for(c),('stockdiscovery','cirrus'))
        c['sample']='unrelated provider failed';self.assertEqual(r.job_for(c),(None,None))
    def test_job_digest_line_closes_on_the_named_jobs_success_on_its_host(self):
        c=self.case(job='jobs_check',private=False,sample='⚠️ rimehealth (CUMULUS): 2026-12-24T01:35 OVERDUE — x')
        self.run_case(c,{'cirrus':{'rimehealth':{'ok':True,'last_run':150}}})
        self.assertEqual(c['status'],'needs-buddy')
        self.run_case(c,{'cumulus1':{'rimehealth':{'ok':True,'last_run':150}}})
        self.assertEqual(c['status'],'verified')
    def test_own_failed_run_closes_but_a_finding_from_a_good_run_does_not(self):
        data={'cumulus1':{'modelhealth':{'ok':True,'last_run':150}}}
        why='Sent by model_health via cumulus1. Its ledger (modelhealth): last run %s at 2026-12-23T05:30 - x.'
        c=self.case(job='model_health',source='cumulus1',private=False,explanation=why%'failed')
        self.run_case(c,data);self.assertEqual(c['status'],'verified')
        c=self.case(job='model_health',source='cumulus1',private=False,explanation=why%'ok')
        self.run_case(c,data);self.assertEqual(c['status'],'needs-buddy')
    def test_a_fault_that_keeps_coming_back_stays_open_for_its_cause(self):
        note='Verified later whole-job success on cirrus: stockdiscovery at x'
        c=self.case(status='regressed',history=[{'t':t,'note':note} for t in (110,120,130)])
        self.run_case(c,{'cirrus':{'stockdiscovery':{'ok':True,'last_run':150}}})
        self.assertEqual(c['status'],'regressed')
    def test_renewal_ownership_bounded_no_deadline_reset(self):
        c=self.case(job='foundation_renewal',private=False,source='cumulus1')
        data={'cirrus':{'foundationrenewalauto':{'ok':False,'last_run':190}}}
        self.run_case(c,data);end=c['workflow']['until']
        self.assertFalse(tw.session_held(c));self.assertTrue(r.active(c,200));self.assertIsNone(worker.scope_outcome(c,200))
        data['cirrus']['foundationrenewalauto']['last_run']=end
        self.run_case(c,data,end+1)
        self.assertEqual(c['workflow']['until'],end)
        self.assertEqual(c['workflow']['state'],'overdue')
        self.assertEqual(worker.scope_outcome(c,end+1)[0],'needs-buddy')
    def test_disappearing_workflow_does_not_silently_hold(self):
        c=self.case(job='renewal_recovery',private=False)
        self.run_case(c,{'cirrus':{'foundationrenewalauto':{'last_run':190}}})
        self.run_case(c,{},201)
        self.assertTrue(r.active(c,201))
        self.run_case(c,{},190+36*3600+1)
        self.assertEqual(c['workflow']['state'],'stale')
        self.assertFalse(r.active(c,190+36*3600+1))

class SelftestIsolation(unittest.TestCase):
    def test_selftest_leaves_a_live_ledger_untouched(self):
        # S825 (T32): on CIRRUS the selftest marked the real failed stockscorecard row handled.
        with tempfile.TemporaryDirectory() as td:
            ledger=Path(td)/'logs/jobs-status.json';ledger.parent.mkdir()
            ledger.write_text('{"stockscorecard":{"ok":false,"last_run":"2026-12-19T09:30:25","epoch":1}}')
            before=ledger.read_bytes()
            with patch.object(tw,'HERE',Path(td)),patch.object(job_status,'STATUS_PATH',ledger), \
                 contextlib.redirect_stdout(io.StringIO()) as out:
                rc=tw.selftest()
            self.assertEqual(ledger.read_bytes(),before)
            self.assertEqual(rc,0,[l for l in out.getvalue().splitlines() if l.startswith('FAIL')])

if __name__=='__main__':unittest.main()
