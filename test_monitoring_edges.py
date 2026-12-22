"""S341 offline failure injection: no models, credentials, sends or live state."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import fleet_status
import cumulus_daily_brief as brief
import foundation_renewal as renewal

class MonitoringEdges(unittest.TestCase):
    def test_fleet_malformed_status_cannot_be_healthy_or_raise(self):
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'status.json'
            for data in [None,[],{'observed':999,'workers':'ab','ok':True},
                         {'observed':999,'workers':[1,2],'ok':'false'},
                         {'observed':999,'workers':42,'ok':True}]:
                with self.subTest(data=data):
                    path.write_text(json.dumps(data))
                    self.assertFalse(fleet_status.check(path,1000)['ok'])

    def test_brief_malformed_incidents_report_unknown_without_crashing(self):
        for data in [{'incidents':[]},{'incidents':{'bad':None}},
                     {'incidents':{'bad':{'first_seen':'yesterday'}}}]:
            with self.subTest(data=data),patch.object(brief,'gather_client_events',return_value={}), \
                 patch.object(brief,'gather_job_lines',return_value={}),patch.object(brief,'gather_skywarden',return_value=[]), \
                 patch.object(brief,'_sudo_cat',return_value=json.dumps(data)):
                _,body=brief.compose()
                self.assertIn('follow-through UNKNOWN',body)
                self.assertNotIn('Unresolved incidents: 0',body)

    def test_brief_shows_open_owner_and_quiet_jobs_without_closing_incident(self):
        row={'incidents':{'failed_runs:billsnow':{'first_seen':100,'state':'action pending','owner':'Cowork','next_check':200}}}
        with patch.object(brief,'gather_client_events',return_value={}), \
             patch.object(brief,'gather_job_lines',return_value={'Bill':['quiet: no material change','failed: upstream unavailable']}), \
             patch.object(brief,'gather_skywarden',return_value=[]),patch.object(brief,'_sudo_cat',return_value=json.dumps(row)):
            _,body=brief.compose()
            for expected in ['Unresolved incidents: 1','owner Cowork','next check 200','quiet: no material change','failed: upstream unavailable']:
                self.assertIn(expected,body)

    def test_renewal_none_wait_remind_and_packet_outcomes(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);creds=root/'creds';creds.write_text('{}')
            registry=root/'registry';registry.write_text('{"projects":{}}')
            with patch.object(renewal,'CREDS',creds),patch.object(renewal,'REGISTRY',registry), \
                 patch.object(renewal,'STATE',root/'state'),patch.object(renewal,'providers_here',return_value=[]), \
                 patch.object(renewal,'served_models',return_value={}),patch.object(renewal,'log'), \
                 patch.object(renewal,'packet_covers',return_value=True), \
                 patch.object(renewal.time,'time',return_value=100), \
                 patch('answer_workflow_eval.renewal_check',return_value=(True,'answer ok')):  # T171: never the live check
                cases=[('none',None,0,0,[],None,True),('wait',200,0,0,[],None,True),
                       ('remind',200,0,0,[],'sent',True),('remind',99,0,0,[],'sent',False),
                       ('remind',200,0,0,[],None,False),('run',200,3,0,[],'sent',True),
                       ('run',200,0,0,[],'sent',False),('run',99,3,0,[],'sent',False),
                       ('run',200,3,1,[],'sent',False),('run',200,3,0,['missing'],'sent',False),
                       ('run',200,3,0,[],'FAILED: network',False),('run',200,3,0,[],None,False)]
                for action,expiry,count,bad,missing,delivery,expected in cases:
                    with self.subTest(action=action,expiry=expiry,count=count,delivery=delivery,bad=bad,missing=missing), \
                         patch.object(renewal,'decide',return_value=action),patch.object(renewal,'earliest_expiry',return_value=expiry), \
                         patch.object(renewal,'notify',return_value=delivery) as notify, \
                         patch.object(renewal,'run_all',return_value=(root,count,bad,missing,0)) as run:
                        self.assertEqual(renewal.main()[0],expected)
                        if action in ('none','wait'):notify.assert_not_called();run.assert_not_called()
                        # S809: the daily run tests only approvals due within DUE_H
                        if action=='run':self.assertEqual(run.call_args[0][4],100+renewal.DUE_H*3600)
                with patch.object(renewal,'decide',return_value='remind'),patch.object(renewal,'earliest_expiry',return_value=200), \
                     patch.object(renewal,'packet_covers',return_value=False),patch.object(renewal,'notify',return_value='sent'), \
                     patch.object(renewal,'run_all',return_value=(root,3,0,[],0)) as run:
                    renewal.main()
                    run.assert_called_once()  # a due approval changed since the packet
                with patch.object(renewal,'earliest_expiry',return_value=10**9),patch.object(renewal,'notify',return_value='sent'), \
                     patch.object(renewal,'run_all',return_value=(root,3,0,[],0)) as run:
                    renewal.main(force=True)
                    self.assertIsNone(run.call_args[0][4])  # --force: every approval, due or not

    def test_day_with_only_the_hoa_approval_due_is_not_an_empty_run(self):
        import approval_grace
        import foundation_renewal as renewal
        # Codex S809: a failed HOA check on such a day must not read as "0 gate failures"
        for rows,expected in (([{'passed':True},{'passed':True}],(2,0)),([{'passed':True},{'passed':False}],(2,1)),([],(0,0))):
            with self.subTest(rows=len(rows)),tempfile.TemporaryDirectory() as td, \
                 patch.object(renewal,'EVROOT',Path(td)),patch.object(renewal,'REGISTRY',Path(td)/'registry.json'), \
                 patch.object(renewal,'on_cumulus',return_value=True),patch.object(renewal,'log'), \
                 patch.object(renewal,'evidence_index',return_value=({},{})),patch.object(renewal,'hoa_check',return_value=rows) as hoa, \
                 patch.object(approval_grace,'replace_source') as grace:
                self.assertEqual(renewal.run_all({},['vllm'],{},{},200)[1:4],expected+([],))
                self.assertEqual(hoa.call_args[0][2],200)
                self.assertEqual(grace.call_args[0],('cumulus',{}))

if __name__=='__main__':unittest.main()
