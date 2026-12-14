import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import answer_attempts as attempts
import email_local_pilot as p
from conversation_memory import Memory
from test_answer_workflow import FakeModels, output, SOURCE

class PilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.live=Memory(self.root)
        self.folder=p.queue.private_dir(self.root/'draft')
        self.row=self.live.add(owner='intake',client='fixture',project='test',thread='t',message_id='m',
            question='When is the planning meeting?',state='needs_review',privacy='CLOUD_ALLOWED')
        self.cfg={'local_pilot':dict(enabled=True,host='cumulus1',privacy='LOCAL_ONLY',send_allowed=False,
                                  starts_at=10,expires_at=100,max_requests=3)}

    def test_policy_host_expiry_and_bounds(self):
        with patch.object(p.queue,'host',return_value='cumulus1'):
            self.assertTrue(p.policy(self.cfg,50));self.assertIsNone(p.policy(self.cfg,100))
            self.cfg['local_pilot']['max_requests']=4
            with self.assertRaises(ValueError):p.policy(self.cfg,50)
        with patch.object(p.queue,'host',return_value='cirrus'):
            with self.assertRaises(ValueError):p.policy(self.cfg,50)

    def test_shadow_keeps_live_state_and_uses_original_budget(self):
        before=self.live.get(self.row['id'])
        shadow=p.ShadowMemory(self.live,self.row,self.folder)
        model=FakeModels([('ollama',output()),('ollama',output())])
        result=p.aw.compose(shadow,shadow.get(self.row['id']),model,SOURCE)
        self.assertEqual(result['state'],'ready')
        self.assertEqual(self.live.get(self.row['id']),before)
        self.assertTrue(all(c[1]['pool']=='local' and c[1]['privacy']=='LOCAL_ONLY' for c in model.calls))
        with self.live.connect() as db:
            row=db.execute('SELECT calls FROM attempt_limits WHERE key=?',(attempts.request_key(before),)).fetchone()
        self.assertEqual(row['calls'],2)
        self.assertTrue(p.prior_attempt(self.live,before))
        self.assertEqual((self.folder/'private-state.json').stat().st_mode&0o777,0o600)

    def test_existing_attempt_and_human_hold_never_reset(self):
        self.assertFalse(p.prior_attempt(self.live,self.row))
        attempts.reserve(self.live,self.row)
        self.assertTrue(p.prior_attempt(self.live,self.row))
        for key in ('requires_buddy','stages','active_stage','attempt_budget'):
            row=copy.deepcopy(self.row);row['meta'][key]=True
            self.assertTrue(p.prior_attempt(self.live,row))

    def test_network_enforcement(self):
        p.network_guard('socket.connect',(None,('127.0.0.1',8000)))
        for addr in [('8.8.8.8',443),('127.0.0.1',25),('localhost',11434),'/tmp/socket']:
            with self.assertRaises(PermissionError):p.network_guard('socket.connect',(None,addr))

    def test_route_rejects_cloud_before_call(self):
        model=p.LocalModels.__new__(p.LocalModels)
        for pool,privacy in [('cloud','LOCAL_ONLY'),('local','CLOUD_ALLOWED')]:
            with self.assertRaises(ValueError):model.call({},pool=pool,privacy=privacy)

    def test_revoked_source_blocks_model_call(self):
        model=p.LocalModels.__new__(p.LocalModels)
        model.validate=lambda:False
        with self.assertRaisesRegex(ValueError,'request_or_pilot_changed'):
            model.call({},pool='local',privacy='LOCAL_ONLY')

    def test_three_job_cap_and_interruption(self):
        base=p.queue.private_dir(self.root/p.queue.DIRECTORY/p.SUBDIR)
        for i in range(3):
            folder=p.queue.private_dir(base/str(i))
            p.queue.deep.save_state(folder/'job.json',{'status':'working'})
        with patch.object(p,'policy',return_value=self.cfg['local_pilot']):
            self.assertEqual(p.tick(self.root,self.cfg,lambda *a:self.fail('must not launch')),'pilot_limit')
        self.assertTrue(all(json.loads(x.read_text())['status']=='interrupted_review' for x in base.glob('*/job.json')))

    def test_one_request_duplicate_and_stale_snapshot(self):
        base=p.queue.private_dir(self.root/p.queue.DIRECTORY/'abc')
        p.queue.deep.save_state(base/'job.json',dict(source_kind='email',request_id='rid',source_digest='snapshot'))
        launches=[]
        def launch(root,folder,timeout,fd):
            launches.append(folder)
            j=json.loads((folder/'job.json').read_text());j['status']='evidence_review'
            p.queue.deep.save_state(folder/'job.json',j);return 0
        with patch.object(p,'policy',return_value=self.cfg['local_pilot']), patch.object(p.queue,'current_source',return_value='snapshot'), patch.object(p,'source',return_value=(self.live,self.row['id'])):
            self.assertEqual(p.tick(self.root,self.cfg,launch),'evidence_review')
            self.assertEqual(p.tick(self.root,self.cfg,launch),'waiting_for_eligible_request')
        self.assertEqual(len(launches),1)

    def test_old_requests_are_not_adopted(self):
        base=p.queue.private_dir(self.root/p.queue.DIRECTORY/'abc')
        p.queue.deep.save_state(base/'job.json',dict(source_kind='email',request_id='rid',source_digest='snapshot'))
        policy=dict(self.cfg['local_pilot'],starts_at=time.time()+1)
        with patch.object(p,'policy',return_value=policy), patch.object(p.queue,'current_source',return_value='snapshot'), patch.object(p,'source',return_value=(self.live,self.row['id'])):
            self.assertEqual(p.tick(self.root,self.cfg,lambda *a:self.fail('old request launched')),'waiting_for_eligible_request')

    def test_prior_research_reservation_is_not_reset(self):
        import client_research_agent as agent
        ledger=agent.Ledger(self.root)
        self.assertFalse(p.prior_research(self.root,'r'))
        ledger.start('deep-draft:'+p.queue.digest('r'))
        self.assertTrue(p.prior_research(self.root,'r'))

    def test_no_eligible_requests(self):
        with patch.object(p,'policy',return_value=self.cfg['local_pilot']):
            self.assertEqual(p.tick(self.root,self.cfg),'waiting_for_eligible_request')

if __name__=='__main__':unittest.main()
