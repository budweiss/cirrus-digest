from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import cowork_callback as cb
import intake_lifecycle as life
from conversation_memory import Memory
import server_request_watch as watch


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.row = ('1','synthetic@example.invalid','PRIVATE SUBJECT','PRIVATE BODY','s716-test')
        self.rid = life.capture(self.root, self.row)
        life.update(self.root, self.row, 'blocked_no_worker', 'cowork',
                    'request needs a research/file/tool worker; reconcile full mail and assign', {'client':'Bill'})
        self.memory = Memory(self.root)

    def ready(self, state='ready', **meta):
        turn = self.memory.add(owner='test',client='Bill',project='test',thread='test',
                               message_id='s716-test',question='PRIVATE QUESTION')
        self.aid = turn['id']
        self.memory.update(self.aid,state=state,answer='PRIVATE CHECKED ANSWER',
                           meta={'attempt_budget':{'calls':2,'limit':6}, **meta})
        life.update(self.root,self.row,'blocked_on_evidence','cowork','review saved attempt',
                    {'answer_request_id':self.aid})
        cb.receipts(self.root).close()
        with closing(cb.receipts(self.root)) as db, db:
            db.execute('INSERT OR IGNORE INTO receipts VALUES (?,?)',(self.rid,1))

    def poll(self):
        return watch.poll(self.root,'cumulus1')

    def snapshot(self):
        with life.connect(self.root) as db:
            return dict(db.execute('SELECT * FROM requests WHERE id=?',(self.rid,)).fetchone())

    def test_recover_saved_checked_answer_without_model_or_send(self):
        self.ready()
        paths = [self.root/'data/conversations/memory.sqlite3',self.root/'data/cowork-callback/receipts.sqlite3']
        before = {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
        result = self.poll()
        self.assertEqual(result['items'],[{'id':self.rid,'reason':'awaiting_send'}])
        row = self.snapshot(); evidence=json.loads(row['evidence'])
        self.assertEqual(row['state'],'ready_for_send')
        self.assertTrue(evidence['explicit_send_required'])
        artifact=json.loads(Path(evidence['artifact']).read_text())
        self.assertEqual(artifact['answer'],'PRIVATE CHECKED ANSWER')
        self.assertEqual(artifact['answer_request_id'],self.aid)
        self.assertEqual(before,{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
        self.assertNotIn('PRIVATE',json.dumps(result))
        self.poll();self.assertEqual(row,self.snapshot())
        self.assertEqual(result['model_calls'],0);self.assertEqual(result['send_attempts'],0)

    def test_terminal_attempt_is_observed_without_replay_or_timestamp_bump(self):
        self.ready('needs_review',requires_buddy=True)
        before=self.snapshot();turn=self.memory.get(self.aid)
        for _ in range(2):self.assertEqual(self.poll()['items'][0]['reason'],'saved_attempt_review_required')
        self.assertEqual(before,self.snapshot());self.assertEqual(turn,self.memory.get(self.aid))

    def test_attachment_handoff_is_not_called_a_saved_attempt(self):
        # S720: Bill's 12-07 handoff (no model run) was reported as saved_attempt_review_required.
        self.ready('needs_review')
        life.update(self.root,self.row,'blocked_no_worker','cowork',
                    'request needs a research/file/tool worker; reconcile full mail and assign',
                    {'attachment_handoff':{'reason':'attachment_requires_file_worker','attachment_count':1,
                                           'original_mime_retained':True,'model_attempt_started':False}})
        before=self.snapshot()
        for _ in range(2):self.assertEqual(self.poll()['items'][0]['reason'],'attachment_review_required')
        self.assertEqual(before,self.snapshot())
        self.assertEqual([r['category'] for r in cb.eligible(self.root)],['capability_unavailable'])

    def test_capability_gap_is_real_blocker_and_not_closed(self):
        before=self.snapshot()
        self.assertEqual(self.poll()['items'][0]['reason'],'capability_review_required')
        self.assertEqual(before,self.snapshot())

    def test_active_turn_and_claims_are_never_stolen(self):
        self.ready('running')
        self.assertEqual(self.poll()['items'][0]['reason'],'worker_state_review_required')
        with life.connect(self.root) as db:db.execute("UPDATE requests SET owner='research-agent',state='working',updated=1")
        before=self.snapshot()
        self.assertEqual(self.poll()['items'][0]['reason'],'worker_progress_overdue')
        self.assertEqual(before,self.snapshot())

    def test_send_uncertainty_and_safety_are_untouched(self):
        self.ready()
        for state in ('sending','delivery_unknown','sent_unverified'):
            with life.connect(self.root) as db:db.execute('UPDATE requests SET state=?',(state,))
            before=self.snapshot();self.assertEqual(self.poll()['items'][0]['reason'],'delivery_uncertain')
            self.assertEqual(before,self.snapshot())
        with life.connect(self.root) as db:db.execute("UPDATE requests SET state='blocked_on_evidence',next_action='safety hold'")
        self.assertEqual(self.poll()['items'][0]['reason'],'protected_review_required')

    def test_prior_terminal_review_is_not_reopened(self):
        self.ready()
        life.update(self.root,self.row,'blocked_no_worker','cowork','review saved attempt',
                    {'callback_review':{'remaining_research_attempts':0,'worker_active':False}})
        before=self.snapshot();self.assertEqual(self.poll()['items'][0]['reason'],'prior_review_required')
        self.assertEqual(before,self.snapshot())

    def test_unknown_or_missing_store_is_not_empty_success(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(FileNotFoundError):watch.poll(d,'cirrus')
        self.poll()
        with life.connect(self.root) as db:db.execute('DELETE FROM requests')
        self.assertEqual(self.poll()['items'][0]['reason'],'missing_request')

    def test_closed_only_with_receipt_or_no_work_disposition(self):
        self.poll()
        with life.connect(self.root) as db:db.execute("UPDATE requests SET state='sent_verified'")
        self.assertEqual(self.poll()['items'][0]['reason'],'delivery_uncertain')
        with life.connect(self.root) as db:db.execute("UPDATE requests SET evidence=?",(json.dumps({'sent_receipt':{'uid':'fixture'}}),))
        self.assertEqual(self.poll()['open'],0)

    def test_reservation_is_never_replayed(self):
        self.ready();folder=self.root/watch.STATE;folder.mkdir()
        with sqlite3.connect(folder/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE recoveries (id TEXT PRIMARY KEY, day TEXT, outcome TEXT)')
            db.execute('INSERT INTO recoveries VALUES (?,?,?)',(self.rid,'2000-01-01','reserved'))
        self.assertEqual(self.poll()['items'][0]['reason'],'recovery_review_required')
        self.assertEqual(self.snapshot()['state'],'blocked_on_evidence')

    def test_host_limits_sum_to_original_ceiling(self):
        self.assertEqual(sum(watch.LIMITS.values()),3)
        self.ready();folder=self.root/watch.STATE;folder.mkdir()
        from datetime import datetime
        from zoneinfo import ZoneInfo
        day=datetime.now(ZoneInfo('America/New_York')).date().isoformat()
        with sqlite3.connect(folder/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE recoveries (id TEXT PRIMARY KEY, day TEXT, outcome TEXT)')
            db.execute('INSERT INTO recoveries VALUES (?,?,?)',('a'*64,day,'reserved'))
        self.assertEqual(watch.poll(self.root,'cirrus')['items'][0]['reason'],'daily_recovery_cap')

    def test_empty_check_no_models_or_external_calls(self):
        with life.connect(self.root) as db:db.execute("UPDATE requests SET state='noted'")
        with patch('subprocess.run',side_effect=AssertionError('external call')):
            self.assertEqual(self.poll()['open'],0)


if __name__=='__main__':unittest.main()
