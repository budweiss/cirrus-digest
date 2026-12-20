#!/usr/bin/env python3
"""Draft-only public research queue. No mailer, send API, or delivery-state mutation.

Operator-owned approvals bind a public brief to an exact local request snapshot.
Unapproved content never reaches search or a model. One round per worker invocation;
interrupted calls are held, never automatically replayed or refunded.
"""
import argparse
from contextlib import contextmanager, closing
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import time

import research_deep as deep

DIRECTORY = 'data/email-research-drafts'
CONFIG = 'config/email-research-drafts.json'
TERMINAL = {'complete_draft', 'partial_draft', 'inconclusive', 'operational_failure',
            'interrupted_review', 'privacy_review', 'budget_hold', 'superseded'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def host():
    return socket.gethostname().split('.')[0]


def private_dir(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


@contextmanager
def lock(path):
    private_dir(Path(path).parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def config(root):
    p = Path(root) / CONFIG
    if not p.exists():
        return None
    cfg = json.loads(p.read_text())
    if cfg.get('mode') != 'draft-only' or cfg.get('host') != host():
        raise ValueError('draft_mode_or_host_required')
    for k, maximum in [('request_usd', 5), ('daily_usd', 10), ('lifetime_usd', 50),
                       ('round_timeout_seconds', 1800)]:
        v = cfg.get(k)
        if not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 < v <= maximum:
            raise ValueError('invalid_' + k)
    if not 0 < cfg.get('total_runtime_seconds', 3600) <= 3600:
        raise ValueError('invalid_total_runtime')
    if not isinstance(cfg.get('approvals', {}), dict):
        raise ValueError('invalid_approvals')
    return cfg


def snapshot(client, turn, context):
    # Hash full available own-word question and the exact context used locally.
    # Never return or log the protected snapshot to the orchestrating chat.
    return digest({'client': client, 'question': turn['question'], 'context': context,
                   'message_id': turn.get('message_id'), 'turn_id': turn.get('id')})


def approval(cfg, rid, source_digest):
    a = cfg.get('approvals', {}).get(rid)
    if not a:
        raise ValueError('public_brief_approval_missing')
    if (a.get('source_digest') != source_digest or a.get('privacy') != 'PUBLIC_ONLY'
            or a.get('approved_by') not in ('Buddy', 'operator')
            or not isinstance(a.get('basis'), str) or not a['basis'].strip()
            or not isinstance(a.get('expires_at'), (int, float))
            or not math.isfinite(a['expires_at']) or a['expires_at'] <= time.time()):
        raise ValueError('public_brief_approval_invalid')
    packet = {k: a.get(k) for k in ('question', 'requirements', 'primary_domains', 'seed_urls')}
    if a.get('public_packet_digest') != digest(packet):
        raise ValueError('public_packet_changed')
    if not isinstance(packet['requirements'], list) or not all(isinstance(x, str) for x in packet['requirements']):
        raise ValueError('requirements_invalid')
    if not packet['requirements']:
        raise ValueError('explicit_requirements_required')
    for name in ('primary_domains', 'seed_urls'):
        if not isinstance(packet[name], list) or not all(isinstance(x, str) for x in packet[name]):
            raise ValueError('source_hints_invalid')
    if len(packet['seed_urls']) > 6 or len(packet['primary_domains']) > 6:
        raise ValueError('source_hints_too_large')
    if not isinstance(packet['question'], str):
        raise ValueError('public_question_invalid')
    deep.new_state(packet['question'], packet['requirements'])
    return packet


def enqueue(root, cfg, rid, source_digest):
    folder = private_dir(Path(root) / DIRECTORY / digest(rid))
    path = folder / 'job.json'
    if path.exists():
        job = json.loads(path.read_text())
        if job['source_digest'] != source_digest:
            job.update(status='superseded', reason='request_context_changed')
            deep.save_state(path, job)
            return job
        if job['status'] != 'privacy_review' or (folder/'state.json').exists():
            return job
    try:
        packet = approval(cfg, rid, source_digest)
        status, reason = 'queued', None
    except ValueError as exc:
        packet, status, reason = None, 'privacy_review', str(exc)
    job = dict(version=1, request_id=rid, source_digest=source_digest, host=host(),
               status=status, reason=reason, packet=packet, created_at=time.time(),
               last_served=0, mode='draft-only', send_allowed=False)
    deep.save_state(path, job)
    return job


def current_source(root, rid):
    """Revalidate eligibility and snapshot locally before every research round."""
    import client_research_agent as agent
    from conversation_memory import Memory
    from mail_attachment_handoff import inventory
    cfg=agent.load_config(root)
    if not cfg: return None
    rows=agent._rows(root,"WHERE id=? AND owner='cowork' AND state IN ('blocked_on_evidence','blocked_no_worker')",(rid,))
    if not rows: return None
    row=rows[0];evidence=json.loads(row['evidence'] or '{}');client=evidence.get('client')
    if client not in cfg['clients'] or time.time()-row['created']>agent.MAX_AGE: return None
    action=row['next_action'] or ''
    if not (action.startswith(agent.ELIGIBLE) or action==agent.BRIDGE_ACTION): return None
    memory=Memory(root);turn=memory.get(evidence.get('answer_request_id'))
    if not turn or turn['state']!='needs_review': return None
    files=inventory(root,rid)
    if files['state']!='checked' or files['attachments']: return None
    context=agent.thread_context(memory,turn,cfg['clients'][client].get('signature'))
    return snapshot(client,turn,context)


def observe(root, cfg):
    """Read held email candidates on their host. No mail contents leave the host."""
    import client_research_agent as agent
    count=0
    for row in agent._rows(root,"WHERE owner='cowork' AND state IN ('blocked_on_evidence','blocked_no_worker')"):
        source=current_source(root,row['id'])
        if source is None: continue
        job=enqueue(root,cfg,row['id'],source)
        job['source_kind']='email'
        deep.save_state(Path(root)/DIRECTORY/digest(row['id'])/'job.json',job)
        count+=1
    return count


def reserve(root, cfg, job):
    """Reserve the entire allowance in the existing email ledger under its run lock.

    Keep the reservation after completion/uncertain calls; actual cost is separate.
    Thus existing email processing observes it, and another deep run cannot reset it.
    """
    import client_research_agent as agent
    ledger = agent.Ledger(root)
    reservation = 'deep-draft:' + digest(job['request_id'])
    with lock(Path(root) / agent.STATE / 'run.lock'):
        with closing(sqlite3.connect(ledger.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT cost,started FROM attempts WHERE id=?', (reservation,)).fetchone()
            since = time.time()-86400
            daily = db.execute('SELECT COALESCE(SUM(cost),0) FROM attempts WHERE started>=?', (since,)).fetchone()[0]
            previous_row = db.execute('SELECT cost,outcome,detail FROM attempts WHERE id=?', (job['request_id'],)).fetchone()
            previous = previous_row[0] if previous_row else 0
            if previous_row:
                prior_detail=json.loads(previous_row[2] or '{}')
                # Legacy fallback drafts can have charges outside this request ledger.
                # Refuse automatic extra spend until those charges are reconciled.
                if prior_detail.get('fallback') or previous_row[1] in ('started','delivery_unknown'):
                    return 0
            lifetime = db.execute("SELECT COALESCE(SUM(cost),0) FROM attempts WHERE id LIKE 'deep-draft:%'").fetchone()[0]
            original = agent.load_config(root)
            daily_cap = min(cfg['daily_usd'], original['daily_budget_usd']) if original else cfg['daily_usd']
            if old:
                if old[0]+previous > cfg['request_usd']: return 0
                if old[1] < since:
                    if daily + old[0] > daily_cap: return 0
                    db.execute('UPDATE attempts SET started=? WHERE id=?',(time.time(),reservation))
                return float(old[0])
            cap = min(cfg['request_usd']-previous, daily_cap-daily, cfg['lifetime_usd']-lifetime)
            if original and ledger.started_since(since) >= original['daily_requests']:
                return 0
            if cap < .25:
                return 0
            db.execute('INSERT INTO attempts VALUES (?,?,?,?,?)',
                       (reservation, time.time(), 'draft_budget_reserved', cap,
                        json.dumps({'mode':'draft-only','refund':'none','send_allowed':False})))
            return cap


def draft(state):
    """Exact checked statements only; no final generative rewrite can add claims."""
    facts = list(state.get('verified_facts', {}).values())
    checked = state.get('checked_assessment', {})
    complete = (state.get('stop_reason') == 'requirements_assessed'
                and checked.get('comparison')
                and all(r['status'] in ('supported','contradicted') for r in checked['comparison']))
    failed = state.get('stop_reason') in ('call_failed', 'interrupted', 'deadline')
    status = 'operational_failure' if failed else ('complete_draft' if complete else ('partial_draft' if facts else 'inconclusive'))
    lines = ['DRAFT ONLY — NOT SENT', '', 'Research status: '+status, '',
             'Here is what the retrieved sources establish:']
    for fact in facts:
        lines += ['', '- '+fact['option']+': '+fact['text']+' (source-checked in round '+str(fact['first_round'])+')']
        lines += ['  Source: '+url for url in fact['sources']]
    if not facts:
        lines += ['', 'This investigation has not established a source-verified answer.']
    lines += ['', 'Requirements and limits:']
    for req in state['requirements']:
        rows = [r for r in checked.get('comparison',[]) if deep.question_key(r['requirement']) == deep.question_key(req)]
        outcome = ', '.join(sorted(set(r['status'] for r in rows))) if rows else 'UNCHECKED'
        lines += ['- '+req+': '+outcome]
    lines += ['', 'Stop reason: '+str(state.get('stop_reason')), 'No recommendation is implied by a partial finding.',
              'Is this what you were looking for?']
    return status, '\n'.join(lines)+'\n'


def child(root, folder):
    """One clean round. Paid/in-flight crash recovery is deliberately not automatic."""
    folder = Path(folder).resolve()
    if folder.parent != (Path(root)/DIRECTORY).resolve():
        raise ValueError('invalid_job_path')
    job = json.loads((folder/'job.json').read_text())
    cfg = config(root)
    if job.get('source_kind')=='email' and current_source(root,job['request_id'])!=job['source_digest']:
        raise ValueError('request_no_longer_eligible')
    packet = approval(cfg, job['request_id'], job['source_digest'])
    if packet != job['packet'] or job['host'] != host() or job['mode'] != 'draft-only':
        raise ValueError('job_binding_changed')
    state_path = folder/'state.json'
    if state_path.exists():
        state = json.loads(state_path.read_text())
        if (state['question']!=packet['question'] or state['requirements']!=packet['requirements']
                or state.get('primary_domains',[])!=packet['primary_domains']
                or state.get('seed_urls',[])!=packet['seed_urls']
                or state['budget_usd']!=job['reserved_usd']):
            raise ValueError('checkpoint_binding_changed')
        if state['stop_reason'] != 'paused':
            raise ValueError('unsafe_restart')
        state['stop_reason'] = None
    else:
        state = deep.new_state(packet['question'], packet['requirements'], budget=job['reserved_usd'])
        state.update(primary_domains=packet['primary_domains'], seed_urls=packet['seed_urls'])
    state.setdefault('execution_versions',[]).append({'round':len(state['rounds'])+1,
        'worker_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'research_sha256':hashlib.sha256(Path(deep.__file__).read_bytes()).hexdigest()})
    deep.save_state(state_path, state)
    try:
        with deep.live_adapters(state) as adapters:
            deep.run(state, *adapters, checkpoint=lambda s:deep.save_state(state_path,s), round_quota=1)
    except Exception as exc:
        state.update(stop_reason='call_failed', setup_error=type(exc).__name__)
        deep.save_state(state_path,state)
    status, text = draft(state)
    with (folder/'draft.txt').open('w') as stream:
        os.chmod(folder/'draft.txt',0o600)
        stream.write(text)
    job.update(status='queued' if state['stop_reason']=='paused' else status,
               last_served=time.time(), stop_reason=state['stop_reason'], rounds=len(state['rounds']),
               actual_estimated_usd=state.get('estimated_spend_usd'),
               continuation=state.get('continuation'), draft_digest=hashlib.sha256(text.encode()).hexdigest())
    deep.save_state(folder/'job.json',job)


def launch(root, folder, timeout, lease_fd):
    proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'child', '--root', str(root),
                             '--folder', str(folder), '--timeout', str(max(1,int(timeout)))], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True, pass_fds=(lease_fd,))
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        return -1


def work(root, cfg, launcher=launch):
    base = private_dir(Path(root)/DIRECTORY)
    with lock(base/'worker.lock') as lease_fd:
        jobs = [(p, json.loads(p.read_text())) for p in base.glob('*/job.json')]
        for p, j in jobs:
            if j['status']=='working':
                # Worker lock acquired => former owner is gone. Do not replay an uncertain call.
                j.update(status='interrupted_review', reason='previous_worker_interrupted')
                deep.save_state(p,j)
        pending = sorted(((p,j) for p,j in jobs if j['status']=='queued'), key=lambda x:x[1]['last_served'])
        if not pending:
            return 'idle'
        p, job = pending[0]
        if job.get('source_kind')=='email' and current_source(root,job['request_id'])!=job['source_digest']:
            job.update(status='superseded',reason='request_no_longer_eligible');deep.save_state(p,job)
            return 'superseded'
        try:
            packet = approval(cfg, job['request_id'], job['source_digest'])
            if packet != job['packet']:
                raise ValueError('approved_packet_changed')
        except ValueError as exc:
            job.update(status='privacy_review',reason=str(exc));deep.save_state(p,job)
            return 'privacy_review'
        if job.get('active_seconds',0) >= cfg.get('total_runtime_seconds',3600):
            job.update(status='operational_failure',reason='total_runtime_limit');deep.save_state(p,job)
            return 'operational_failure'
        allowance = reserve(root,cfg,job)
        if not allowance:
            job.update(status='budget_hold');deep.save_state(p,job)
            return 'budget_hold'
        job.update(status='working', reserved_usd=allowance, last_served=time.time())
        deep.save_state(p,job)
        start=time.monotonic()
        timeout=min(cfg['round_timeout_seconds'],cfg.get('total_runtime_seconds',3600)-job.get('active_seconds',0))
        code = launcher(root,p.parent,timeout,lease_fd)
        result = json.loads(p.read_text())
        result['active_seconds']=job.get('active_seconds',0)+time.monotonic()-start
        deep.save_state(p,result)
        if code or result['status']=='working':
            result.update(status='interrupted_review',reason='worker_timeout_or_failure')
            deep.save_state(p,result)
        return result['status']


def dispatch(root):
    """Nonblocking draft-only hook from the existing email poll; absent config is off."""
    if config(root) is None: return False
    subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'tick','--root',str(root)],
                     stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
    return True


def selftest():
    """Run the synthetic approval and spending checks without starting a worker."""
    import unittest
    from test_email_research_drafts import DraftTests
    suite = unittest.TestSuite(DraftTests(name) for name in (
        'test_no_approval_no_cloud_packet',
        'test_changed_approval_expired_and_missing_requirements_rejected',
        'test_daily_and_lifetime_reservation_cap',
        'test_revoked_approval_prevents_worker',
    ))
    return unittest.TextTestRunner().run(suite).wasSuccessful()


def main(argv=None):
    if (sys.argv[1:] if argv is None else argv) == ['--selftest']:
        return 0 if selftest() else 1
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command',choices=['scan','work','tick','status','child'])
    ap.add_argument('--root',type=Path,default=Path(__file__).resolve().parent)
    ap.add_argument('--folder',type=Path)
    ap.add_argument('--timeout',type=int)
    args=ap.parse_args(argv)
    if args.command=='child':
        if os.getpgrp()!=os.getpid() or not args.timeout or not 0 < args.timeout <= 1800:
            raise ValueError('child_requires_isolated_process_group_and_deadline')
        signal.signal(signal.SIGALRM,lambda *_:os.killpg(os.getpgrp(),signal.SIGKILL))
        signal.alarm(args.timeout)
        try:child(args.root,args.folder)
        finally:signal.alarm(0)
        return
    cfg=config(args.root)
    if not cfg:
        print(json.dumps({'enabled':False,'send_allowed':False}));return
    observed=None
    try:
        if args.command in ('scan','tick'):
            with lock(Path(args.root)/DIRECTORY/'worker.lock'):
                observed=observe(args.root,cfg)
                deep.save_state(Path(args.root)/DIRECTORY/'last-scan.json',
                    {'observed_at':time.time(),'eligible_count':observed,'host':host(),
                     'mode':'draft-only','send_allowed':False,'status':'ok'})
        if args.command=='work' or (args.command=='tick' and cfg.get('run_approved') is True):
            work(args.root,cfg)
        if args.command=='tick' and cfg.get('local_pilot',{}).get('enabled') is True:
            import email_local_pilot
            result=email_local_pilot.tick(args.root,cfg)
            deep.save_state(Path(args.root)/DIRECTORY/'last-local-pilot.json',
                {'observed_at':time.time(),'status':result,'privacy':'LOCAL_ONLY','send_allowed':False})
    except BlockingIOError:
        print(json.dumps({'status':'busy','send_allowed':False}));return
    except Exception as exc:
        receipt={'observed_at':time.time(),'status':'failed','error_type':type(exc).__name__,
                 'mode':'draft-only','send_allowed':False}
        deep.save_state(Path(args.root)/DIRECTORY/'last-scan.json',receipt)
        if cfg.get('local_pilot',{}).get('enabled') is True:
            deep.save_state(Path(args.root)/DIRECTORY/'last-local-pilot.json',dict(receipt,privacy='LOCAL_ONLY'))
        print(json.dumps(receipt));return 2
    counts={}
    for p in (args.root/DIRECTORY).glob('*/job.json'):
        j=json.loads(p.read_text());counts[j['status']]=counts.get(j['status'],0)+1
    print(json.dumps({'mode':'draft-only','send_allowed':False,'counts':counts}))


if __name__=='__main__':
    raise SystemExit(main())
