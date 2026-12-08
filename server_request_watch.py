"""S716: owned-server callback monitoring and deterministic checkpoint recovery.

No model, mailbox, send, shell execution, or desktop dependency. Existing qualified
workers keep their own schedules/budgets. A saved ready answer may be restored to
an approval-held artifact; every other gap stays a concrete human-review item.
"""
import argparse
from contextlib import closing
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

import cowork_callback as cb
import intake_lifecycle as life

STATE = 'data/server-request-watch'
UNCERTAIN = {'sending', 'sent_unverified', 'delivery_unknown'}
LIMITS = {'cirrus': 1, 'cumulus1': 2}  # combined ceiling three; no shared network dependency


def atomic_json(path, data):
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as f:
        os.chmod(temporary, 0o600)
        json.dump(data, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)


def turn_for(root, aid):
    if not isinstance(aid, str) or not re.fullmatch('[0-9a-f]{20}', aid):
        return None
    path = root / 'data/conversations/memory.sqlite3'
    if not path.exists():
        return None
    with closing(cb.readonly(path)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM turns WHERE id=?', (aid,)).fetchone()
        if row:
            row = dict(row)
            row['meta'] = json.loads(row['meta'])
        return row


def recover_ready(root, rid, observed, turn, ledger, host, now):
    """Atomic lifecycle claim/CAS plus the answer worker's existing lock.

    Never change the turn or its budget. Reserve before artifact creation; a
    crash leaves a visible uncertain recovery instead of an automatic replay.
    """
    lock_path = root / 'data/conversations/intake-answer.lock'
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'worker_busy'
        with life.connect(root) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM requests WHERE id=?', (rid,)).fetchone()
            current = turn_for(root, turn['id'])
            if not row or dict(row) != observed or current != turn:
                return 'state_changed'
            day = datetime.fromtimestamp(now, ZoneInfo('America/New_York')).date().isoformat()
            if ledger.execute('SELECT 1 FROM recoveries WHERE id=?', (rid,)).fetchone():
                return 'recovery_review_required'
            if ledger.execute('SELECT count(*) FROM recoveries WHERE day=?', (day,)).fetchone()[0] >= LIMITS[host]:
                return 'daily_recovery_cap'
            with ledger:
                ledger.execute('INSERT INTO recoveries VALUES (?,?,?)', (rid, day, 'reserved'))
            artifact = root / STATE / (rid + '.json')
            atomic_json(artifact, {'request_id': rid, 'answer_request_id': turn['id'],
                                  'answer': turn['answer'], 'explicit_send_required': True})
            evidence = json.loads(row['evidence'])
            evidence.update(artifact=str(artifact), artifact_sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                            explicit_send_required=True,
                            server_callback_review={'finding': 'saved_ready_answer_restored', 'at': now})
            db.execute("UPDATE requests SET state='ready_for_send',owner='cowork',next_action=?,updated=?,evidence=? WHERE id=?",
                       ('review saved draft and obtain specific send approval', now, json.dumps(evidence), rid))
        with ledger:
            ledger.execute("UPDATE recoveries SET outcome='ready_for_send' WHERE id=?", (rid,))
        return 'awaiting_send'


def assess(root, row, now, ledger, host):
    evidence = json.loads(row['evidence'])
    state = row['state']
    if state == 'noted' or (state == 'sent_verified' and evidence.get('sent_receipt')):
        return None
    if any(type(t) not in (int, float) or not math.isfinite(t) or t > now
           for t in (row['created'], row['updated'])):
        return 'invalid_progress_time'
    if state in UNCERTAIN or (state == 'sent_verified' and not evidence.get('sent_receipt')):
        return 'delivery_uncertain'
    if state == 'ready_for_send':
        return 'awaiting_send'
    # Observe claimed work; age does not establish that a worker died.
    if row['owner'] != 'cowork' or state not in ('blocked_no_worker', 'blocked_on_evidence'):
        return 'worker_progress_overdue' if now - row['updated'] >= cb.STALL_SECONDS else 'worker_active'
    action = row['next_action'].lower()
    if any(x in action for x in ('safety', 'catch-up', 'reconcile delivery', 'uncertain', 'interrupted')):
        return 'protected_review_required'
    if evidence.get('callback_review'):
        return 'prior_review_required'
    turn = turn_for(root, evidence.get('answer_request_id'))
    if turn:
        meta = turn['meta']
        if turn['state'] in ('sending', 'delivery_unknown', 'delivered') or meta.get('delivery_confirmed'):
            return 'delivery_uncertain'
        if turn['state'] == 'running' or meta.get('active_stage'):
            return 'worker_state_review_required'
        if turn['state'] == 'ready' and turn['answer'] and not any(meta.get(k) for k in
                ('requires_buddy', 'progress_check', 'delivery_confirmed')):
            return recover_ready(root, row['id'], row, turn, ledger, host, now)
        if turn['state'] == 'needs_review':
            # S710 file handoff: no model ran, so there is no saved attempt to review.
            return ('attachment_review_required' if evidence.get('attachment_handoff')
                    else 'saved_attempt_review_required')
    return 'capability_review_required'


def poll(root, host, now=None):
    root = Path(root).resolve()
    now = time.time() if now is None else now
    folder = root / STATE
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (folder / 'run.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'busy': True}
        with closing(sqlite3.connect(folder / 'ledger.sqlite3')) as ledger:
            os.chmod(folder / 'ledger.sqlite3', 0o600)
            ledger.execute('CREATE TABLE IF NOT EXISTS tracked (id TEXT PRIMARY KEY, discovered REAL)')
            ledger.execute('CREATE TABLE IF NOT EXISTS recoveries (id TEXT PRIMARY KEY, day TEXT, outcome TEXT)')
            candidates = {r['id'] for r in cb.eligible(root)}
            receipt_path = root / 'data/cowork-callback/receipts.sqlite3'
            if receipt_path.exists():
                with closing(cb.readonly(receipt_path)) as db:
                    candidates.update(r[0] for r in db.execute('SELECT id FROM receipts'))
            # Follow ready checkpoints and existing session handoffs even if the
            # previous desktop never received them. Safety holds stay excluded.
            with closing(cb.readonly(root / 'data/intake-lifecycle/requests.sqlite3')) as db:
                db.row_factory = sqlite3.Row
                rows = {r['id']: dict(r) for r in db.execute('SELECT * FROM requests')}
            for rid, row in rows.items():
                ev = json.loads(row['evidence'])
                if ev.get('client', '').lower() not in cb.CLIENTS:
                    continue
                if row['state'] == 'ready_for_send' or row['owner'] == 'cowork-session':
                    candidates.add(rid)
                elif row['owner'] == 'cowork' and row['state'] in ('blocked_on_evidence', 'blocked_no_worker'):
                    turn = turn_for(root, ev.get('answer_request_id'))
                    if turn and turn['state'] == 'ready':
                        candidates.add(rid)
            if any(not re.fullmatch('[0-9a-f]{64}', rid) for rid in candidates):
                raise ValueError('invalid identity')
            with ledger:
                ledger.executemany('INSERT OR IGNORE INTO tracked VALUES (?,?)', [(rid, now) for rid in candidates])
            items = []
            for (rid,) in ledger.execute('SELECT id FROM tracked ORDER BY id').fetchall():
                reason = assess(root, rows[rid], now, ledger, host) if rid in rows else 'missing_request'
                if reason:
                    items.append({'id': rid, 'reason': reason})
            report = {'version': 1, 'host': host, 'checked_at': now, 'open': len(items),
                      'items': items, 'model_calls': 0, 'send_attempts': 0}
            atomic_json(folder / 'status.json', report)
            return report


def notify_changes(root, host, report, send):
    """Reserve each request/reason once, including uncertain sends, under a lock.

    Removing an item or returning to an already reported reason is not a new
    decision. New reasons still surface. No client text enters the notice.
    """
    folder = root / STATE
    with (folder / 'notice.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = folder / 'notice.json'
        old = json.loads(marker.read_text()) if marker.exists() else {}
        alerts = [i for i in report['items'] if i['reason'] not in
                  ('worker_active', 'worker_busy', 'state_changed')]
        fingerprint = hashlib.sha256(json.dumps(alerts, sort_keys=True).encode()).hexdigest()
        entries = old.get('entries', {})
        # An exact legacy snapshot proves these items were already attempted.
        if 'entries' not in old and old.get('fingerprint') == fingerprint:
            for i in alerts:
                entries[i['id'] + ':' + i['reason']] = old.get('state', 'delivery_unknown')
        fresh = [i for i in alerts if i['id'] + ':' + i['reason'] not in entries]
        state = {'version': 2, 'entries': entries, 'at': time.time()}
        # Preserve a legacy ambiguous send even if the request set has changed.
        state['legacy_uncertain'] = old.get('legacy_uncertain', False) or (
            'entries' not in old and old.get('state') == 'delivery_unknown')
        for i in fresh:
            entries[i['id'] + ':' + i['reason']] = 'delivery_unknown'
        atomic_json(marker, state)
        if fresh:
            accepted = send('Server request review on %s: %d new or changed item(s). %s. '
                            'Private details remain on the server.' %
                            (host, len(fresh), ', '.join(sorted({i['reason'] for i in fresh}))))
            if accepted:
                for i in fresh:
                    entries[i['id'] + ':' + i['reason']] = 'accepted_by_health_route'
                atomic_json(marker, state)
        return state['legacy_uncertain'] or 'delivery_unknown' in entries.values()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--host', required=True, choices=LIMITS)
    p.add_argument('--test-root', type=Path)
    args = p.parse_args()
    root = args.test_root or Path(__file__).resolve().parent
    if args.test_root and not (root / '.callback-test-root').is_file():
        p.error('synthetic fixture marker required')
    try:
        report = poll(root, args.host)
        if not args.test_root and not report.get('busy'):
            import job_status
            job_status.STATUS_PATH = root / 'logs/jobs-status.json'
            job_status.record('serverrequestwatch', True, 'open=%d; server-local review status available' % report['open'])
            from vendor_mail_watch import telegram
            if notify_changes(root, args.host, report, telegram):
                job_status.record('serverrequestwatch', False, 'health notice delivery uncertain; inspect local notice ledger')
        print(json.dumps(report))
        return 0
    except Exception as exc:
        if not args.test_root:
            import job_status
            job_status.STATUS_PATH = root / 'logs/jobs-status.json'
            job_status.record('serverrequestwatch', False, 'monitor failed: ' + type(exc).__name__)
        print(json.dumps({'error_type': type(exc).__name__}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
