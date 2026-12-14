"""CUMULUS1-only, three-request private draft pilot. No searches or delivery."""
import copy
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
from contextlib import closing
import subprocess
import sys
import time

import answer_attempts
import answer_workflow as aw
from conversation_memory import Memory
import email_research_drafts as queue

SUBDIR = 'local-pilot'


def policy(cfg, now=None):
    p = cfg.get('local_pilot', {})
    now = time.time() if now is None else now
    if not p.get('enabled'):
        return None
    if (queue.host() != 'cumulus1' or p.get('host') != 'cumulus1'
            or p.get('privacy') != 'LOCAL_ONLY' or p.get('send_allowed') is not False
            or type(p.get('max_requests')) is not int or not 1 <= p['max_requests'] <= 3
            or not isinstance(p.get('starts_at'), (int, float))
            or not isinstance(p.get('expires_at'), (int, float))
            or not 0 < p['expires_at']-p['starts_at'] <= 172800):
        raise ValueError('invalid_local_pilot')
    return p if p['starts_at'] <= now < p['expires_at'] else None


class ShadowMemory:
    """Draft state stays separate; the ORIGINAL request owns its attempt ledger."""
    def __init__(self, live, row, folder):
        self.live, self.folder = live, Path(folder)
        self.row = copy.deepcopy(row)
        self.row.update(state='queued', privacy='LOCAL_ONLY')
        self.save()

    def save(self):
        queue.deep.save_state(self.folder/'private-state.json', self.row)

    def connect(self):
        return self.live.connect()

    def get(self, key):
        assert key == self.row['id']
        return copy.deepcopy(self.row)

    def update(self, key, *, state=None, answer=None, meta=None, privacy=None):
        assert key == self.row['id']
        if privacy not in (None, 'LOCAL_ONLY'):
            raise ValueError('private_only')
        if state: self.row['state'] = state
        if answer is not None: self.row['answer'] = answer
        self.row['meta'].update(meta or {})
        self.save()
        return self.get(key)

    def history(self, *args, **kwargs):
        return self.live.history(*args, **kwargs)

    def thread_review(self, row):
        return self.live.thread_review(row)

    def review_packet(self, row):
        self.save()


def prior_attempt(live, row):
    # Never turn legacy/unreconciled attempts or a human-review hold into a fresh try.
    if any(row['meta'].get(k) for k in ('stages','active_stage','attempt_budget','requires_buddy')):
        return True
    with live.connect() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='attempt_limits'").fetchone()
        return bool(exists and db.execute('SELECT 1 FROM attempt_limits WHERE key=?',
                                         (answer_attempts.request_key(row),)).fetchone())


def prior_research(root, rid):
    import client_research_agent as agent
    path=Path(root)/agent.STATE/'ledger.sqlite3'
    if not path.exists(): return False
    with closing(sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True)) as db:
        return bool(db.execute('SELECT 1 FROM attempts WHERE id IN (?,?)',
            (rid,'deep-draft:'+queue.digest(rid))).fetchone())


class LocalModels:
    def __init__(self, root, validate=lambda: True):
        self.validate=validate
        creds = json.loads((Path(root)/'config/credentials.json').read_text())
        if creds.get('ollama_url', '').rstrip('/') != 'http://127.0.0.1:8000':
            raise ValueError('owned_endpoint_mismatch')
        if creds.get('ollama_model') != 'gpt-oss:120b':
            raise ValueError('owned_model_mismatch')
        # Locality proof: the systemd-owned executable really serves on this host.
        pid = subprocess.check_output(['systemctl','show','ollama','-p','MainPID','--value'],text=True).strip()
        command=subprocess.check_output(['systemctl','show','ollama','-p','ExecStart','--value'],text=True)
        if not pid.isdigit() or int(pid) <= 0 or 'path=/usr/local/bin/ollama ;' not in command:
            raise ValueError('owned_process_missing')
        if b'serve' not in Path('/proc',pid,'cmdline').read_bytes().split(b'\0'):
            raise ValueError('owned_process_not_server')
        gateway=Path.home()/'model-serving/gpt-oss/gpt_endpoint.py'
        if hashlib.sha256(gateway.read_bytes()).hexdigest() != '47440a952d6431057e021843c22af3779a7705c0a638a81a48fe680067ab12ab':
            raise ValueError('gateway_review_changed')
        gateway_pid=subprocess.check_output(['systemctl','--user','show','gpt-oss-primary','-p','MainPID','--value'],text=True).strip()
        if not gateway_pid.isdigit() or str(gateway).encode() not in Path('/proc',gateway_pid,'cmdline').read_bytes().split(b'\0'):
            raise ValueError('owned_gateway_missing')
        records=json.loads((Path(root)/'config/answer-workflow-capabilities.json').read_text())
        self.exclude={r['id'] for r in records['evaluations'] if r['id'] != 'ollama'}
        self.inner=aw.Models(root,creds)

    def call(self, payload, **kwargs):
        if kwargs['pool'] != 'local' or kwargs['privacy'] != 'LOCAL_ONLY':
            raise ValueError('local_only')
        if not self.validate(): raise ValueError('request_or_pilot_changed')
        kwargs['exclude']=tuple(set(kwargs.get('exclude',())) | self.exclude)
        result=self.inner.call(payload,**kwargs)
        if result['provider']!='ollama' or result['model']!='gpt-oss:120b':
            raise ValueError('local_result_identity_mismatch')
        return result


def network_guard(event, args):
    # This child has no action tools. Enforce the boundary below model routing too.
    if event == 'socket.connect':
        address=args[1]
        if not isinstance(address, tuple) or address[:2] != ('127.0.0.1',8000):
            raise PermissionError('pilot_network_destination_blocked')


def source(root, rid):
    import client_research_agent as agent
    rows=agent._rows(root,'WHERE id=?',(rid,))
    if not rows: raise ValueError('missing_source')
    turn_id=json.loads(rows[0]['evidence'])['answer_request_id']
    return Memory(root), turn_id


def child(root, folder):
    cfg=queue.config(root)
    if not policy(cfg): raise ValueError('pilot_expired')
    job=json.loads((folder/'job.json').read_text())
    if queue.current_source(root,job['request_id']) != job['source_digest']:
        raise ValueError('source_changed')
    live, turn_id=source(root,job['request_id'])
    row=live.get(turn_id)
    if prior_attempt(live,row) or prior_research(root,job['request_id']):
        job['status']='prior_attempt_review'
    else:
        shadow=ShadowMemory(live,row,folder)
        models=LocalModels(root,lambda: bool(policy(queue.config(root))) and
            queue.current_source(root,job['request_id'])==job['source_digest'])
        sys.addaudithook(network_guard)
        result=aw.compose(shadow,shadow.get(row['id']),models)
        job.update(status=('clarification_draft' if result['meta'].get('progress_check') else 'checked_draft')
                   if result['state']=='ready' else 'evidence_review',
                   calls=result['meta'].get('attempt_budget',{}).get('calls',0))
        if queue.current_source(root,job['request_id']) != job['source_digest']:
            job['status']='superseded'
        if job['status'] in ('checked_draft','clarification_draft'):
            fd=os.open(folder/'draft.txt',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'w') as f: f.write('DRAFT ONLY — NOT SENT\n\n'+result['answer'])
    job['finished_at']=time.time()
    queue.deep.save_state(folder/'job.json',job)


def launch(root, folder, timeout, fd):
    proc=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),str(root),str(folder)],
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True,pass_fds=(fd,))
    try: return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid,signal.SIGKILL);proc.wait();return -1


def tick(root, cfg, launcher=launch):
    p=policy(cfg)
    if not p: return 'inactive'
    base=queue.private_dir(Path(root)/queue.DIRECTORY/SUBDIR)
    with queue.lock(base/'worker.lock') as fd:
        jobs=list(base.glob('*/job.json'))
        for path in jobs:
            job=json.loads(path.read_text())
            if job['status']=='working':
                job['status']='interrupted_review';queue.deep.save_state(path,job)
        if len(jobs)>=p['max_requests']: return 'pilot_limit'
        for path in sorted((Path(root)/queue.DIRECTORY).glob('*/job.json')):
            original=json.loads(path.read_text())
            folder=base/path.parent.name
            if (folder/'job.json').exists() or original.get('source_kind')!='email': continue
            rid=original['request_id']
            snapshot=queue.current_source(root,rid)
            if snapshot is None or snapshot!=original['source_digest']: continue
            live,key=source(root,rid);row=live.get(key)
            if row['created']<p['starts_at']: continue
            folder=queue.private_dir(folder)
            job=dict(request_id=rid,source_digest=snapshot,status='working',started_at=time.time(),
                     privacy='LOCAL_ONLY',send_allowed=False)
            queue.deep.save_state(folder/'job.json',job)
            code=launcher(root,folder,min(600,p['expires_at']-time.time()),fd)
            job=json.loads((folder/'job.json').read_text())
            if code or job['status']=='working':
                job['status']='interrupted_review';queue.deep.save_state(folder/'job.json',job)
            return job['status']
        return 'waiting_for_eligible_request'


if __name__=='__main__':
    if len(sys.argv)!=3 or os.getpgrp()!=os.getpid(): raise SystemExit(2)
    signal.signal(signal.SIGALRM,lambda *_:os.killpg(os.getpgrp(),signal.SIGKILL))
    signal.alarm(600)
    child(Path(sys.argv[1]),Path(sys.argv[2]))
