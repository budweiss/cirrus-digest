"""S649: export only eligible technical holds; never export request contents.

Intake already owns polling, local answering and specialist jobs. Its durable
lifecycle is the source queue while the MacBook is offline. This adapter records
callback receipts separately; receipt is not a claim, answer or delivery.
"""
import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time

CLIENTS = {'bill', 'aggie', 'alyssa', 'justin', 'rob'}
STALL_SECONDS = 3600


def work_status(root, now=None):
    """Observe acknowledged work, without claiming, retrying or touching budgets.

    The existing lifecycle updated timestamp is the progress checkpoint. A
    receipt alone never closes work. Only verified delivery or a noted no-work
    disposition closes monitoring. Fixture receipts live in separate roots.
    """
    root = Path(root)
    now = time.time() if now is None else now
    result = {'open': 0, 'alerts': []}
    path = root / 'data/cowork-callback/receipts.sqlite3'
    if not path.exists():
        return result
    with closing(readonly(path)) as receipt_db, closing(readonly(
            root / 'data/intake-lifecycle/requests.sqlite3')) as lifecycle:
        for rid, received in receipt_db.execute('SELECT id,received FROM receipts ORDER BY id'):
            if not re.fullmatch('[0-9a-f]{64}', rid):
                raise ValueError('invalid receipt identity')
            row = lifecycle.execute('SELECT state,updated,evidence FROM requests WHERE id=?', (rid,)).fetchone()
            if row and (row[0] == 'noted' or
                        (row[0] == 'sent_verified' and json.loads(row[2]).get('sent_receipt'))):
                continue
            result['open'] += 1
            if row is None:
                result['alerts'].append({'id': rid, 'reason': 'missing_request'})
                continue
            state, updated, raw_evidence = row
            if any(type(t) not in (int, float) or not math.isfinite(t) or t > now
                   for t in (received, updated)):
                result['alerts'].append({'id': rid, 'reason': 'invalid_progress_time'})
                continue
            if now - max(received, updated) < STALL_SECONDS:
                continue
            evidence = json.loads(raw_evidence)
            review = evidence.get('callback_review') or {}
            terminal_reviewed = (state == 'blocked_no_worker' and isinstance(review, dict)
                                 and review.get('finding') in (
                                     'terminal_research_attempt_no_verified_answer',
                                     'terminal_research_attempt_no_verified_answer_or_resumable_draft')
                                 and review.get('remaining_research_attempts') == 0
                                 and review.get('worker_active') is False
                                 and not evidence.get('artifact') and not evidence.get('sent_receipt'))
            reason = ('awaiting_send' if state == 'ready_for_send' else
                      'delivery_uncertain' if state in ('sent_unverified', 'sending', 'delivery_unknown') else
                      'terminal_review_required' if terminal_reviewed else 'no_progress')
            result['alerts'].append({'id': rid, 'reason': reason})
    return result


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def eligible(root):
    """No free-text fields cross the boundary, including reasons and subjects."""
    root = Path(root)
    path = root / 'data/intake-lifecycle/requests.sqlite3'
    if not path.exists():
        raise FileNotFoundError('intake lifecycle unavailable')
    answer_path = root / 'data/conversations/memory.sqlite3'
    found = []
    with closing(readonly(path)) as db:
        rows = db.execute("SELECT id,state,next_action,evidence FROM requests "
                          "WHERE owner='cowork' AND state IN ('blocked_no_worker','blocked_on_evidence') ORDER BY created,id")
        for rid, state, action, raw in rows:
            evidence = json.loads(raw)
            # Safety, reconciliation and uncertain delivery are not technical
            # exhaustion. Existing owner notices remain responsible for them.
            if evidence.get('client', '').lower() not in CLIENTS:
                continue
            if not re.fullmatch('[0-9a-f]{64}', rid):
                continue
            category, calls = None, 0
            if state == 'blocked_no_worker' and action in (
                'request needs a research/file/tool worker; reconcile full mail and assign',
                'build from the attached file needs a session; assign',
                'assign capable worker after full-mail reconciliation',
            ):
                category = 'capability_unavailable'
            elif state == 'blocked_on_evidence' and 'safety hold' not in action.lower():
                aid = evidence.get('answer_request_id')
                if not isinstance(aid, str) or not re.fullmatch('[0-9a-f]{20}', aid) or not answer_path.exists():
                    continue
                with closing(readonly(answer_path)) as answers:
                    row = answers.execute('SELECT state,meta FROM turns WHERE id=?', (aid,)).fetchone()
                if not row or row[0] != 'needs_review':
                    continue
                meta = json.loads(row[1])
                if meta.get('active_stage') or meta.get('delivery_confirmed') or meta.get('recovered'):
                    continue
                stages = meta.get('stages', {})
                budget = meta.get('attempt_budget', {})
                calls = budget.get('calls', 0)
                # Only the actual answer ladder's terminal technical reasons.
                # Never infer exhaustion from the human-readable held label.
                if (meta.get('reason') in (
                    'Local attempts exhausted; private work stays local.',
                    'Bounded attempts exhausted; review the saved evidence before further work.',
                ) and isinstance(calls, int) and 1 <= calls <= 6 and stages
                        and all(isinstance(v, dict) for v in stages.values())):
                    category = 'answer_attempts_exhausted'
            if category:
                found.append({'id': rid, 'category': category, 'calls': calls})
    return found


def receipts(root):
    directory = Path(root) / 'data/cowork-callback'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / 'receipts.sqlite3'
    db = sqlite3.connect(path, timeout=15)
    os.chmod(path, 0o600)
    db.execute('CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, received REAL NOT NULL)')
    return db


def pending(root):
    candidates = eligible(root)
    with closing(receipts(root)) as db:
        received = {r[0] for r in db.execute('SELECT id FROM receipts')}
    return [r for r in candidates if r['id'] not in received]


def acknowledge(root, rid):
    if not re.fullmatch('[0-9a-f]{64}', rid):
        raise ValueError('invalid request id')
    with closing(receipts(root)) as db:
        if db.execute('SELECT 1 FROM receipts WHERE id=?', (rid,)).fetchone():
            return True
        if rid not in {r['id'] for r in eligible(root)}:
            return False
        with db:
            db.execute('INSERT INTO receipts VALUES (?,?)', (rid, time.time()))
    return True


def _mkdb(path, ddl, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    with db:
        db.execute(ddl)
        db.executemany('INSERT INTO ' + ('requests' if 'requests' in ddl else 'turns') +
                        ' VALUES (' + ','.join('?' * len(rows[0])) + ')', rows) if rows else None
    db.close()


def selftest():
    import tempfile

    rid_a = 'a' * 64
    rid_b = 'b' * 64
    rid_missing = 'c' * 64
    aid = 'd' * 20

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        # --- eligible(): capability_unavailable case ---
        (root / 'data/intake-lifecycle').mkdir(parents=True)
        lifecycle_path = root / 'data/intake-lifecycle/requests.sqlite3'
        db = sqlite3.connect(lifecycle_path)
        with db:
            db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY, owner TEXT, state TEXT, '
                       'next_action TEXT, created REAL, updated REAL, evidence TEXT)')
            db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?)', (
                rid_a, 'cowork', 'blocked_no_worker',
                'request needs a research/file/tool worker; reconcile full mail and assign',
                1.0, 1.0, json.dumps({'client': 'bill'})))
            # ineligible: client not in CLIENTS
            db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?)', (
                rid_b, 'cowork', 'blocked_no_worker',
                'request needs a research/file/tool worker; reconcile full mail and assign',
                1.0, 1.0, json.dumps({'client': 'someoneelse'})))
        db.close()

        found = eligible(root)
        ids = {r['id'] for r in found}
        assert rid_a in ids, 'expected capability_unavailable request to be eligible'
        assert rid_b not in ids, 'ineligible client must not be exported'
        rec_a = next(r for r in found if r['id'] == rid_a)
        assert rec_a['category'] == 'capability_unavailable'

        # --- pending()/acknowledge() ---
        pend = pending(root)
        assert {r['id'] for r in pend} == {rid_a}, 'pending should list unacknowledged eligible requests only'

        assert acknowledge(root, rid_a) is True, 'acknowledging an eligible request must succeed'
        assert acknowledge(root, rid_a) is True, 'repeat acknowledge of same id must be idempotent true'
        assert acknowledge(root, rid_missing) is False, 'acknowledging an ineligible/unknown id must fail'

        pend_after = pending(root)
        assert pend_after == [], 'acknowledged request must no longer be pending'

        try:
            acknowledge(root, 'not-a-valid-hex-id')
            assert False, 'acknowledge must reject malformed ids'
        except ValueError:
            pass

        # --- work_status(): missing_request alert ---
        status = work_status(root, now=10 ** 9)
        alerts = {a['id']: a['reason'] for a in status['alerts']}
        assert status['open'] >= 1
        # rid_a is acknowledged but lifecycle state is blocked_no_worker, not noted/sent_verified
        assert rid_a in alerts

        # --- work_status(): stalled, no_progress ---
        with tempfile.TemporaryDirectory() as tmp2:
            root2 = Path(tmp2)
            (root2 / 'data/intake-lifecycle').mkdir(parents=True)
            (root2 / 'data/cowork-callback').mkdir(parents=True)
            lc = sqlite3.connect(root2 / 'data/intake-lifecycle/requests.sqlite3')
            with lc:
                lc.execute('CREATE TABLE requests (id TEXT PRIMARY KEY, owner TEXT, state TEXT, '
                           'next_action TEXT, created REAL, updated REAL, evidence TEXT)')
                lc.execute('INSERT INTO requests VALUES (?,?,?,?,?,?,?)', (
                    rid_a, 'cowork', 'ready_for_send', 'send it', 1.0, 1.0, json.dumps({})))
            lc.close()
            rc = sqlite3.connect(root2 / 'data/cowork-callback/receipts.sqlite3')
            with rc:
                rc.execute('CREATE TABLE receipts (id TEXT PRIMARY KEY, received REAL NOT NULL)')
                rc.execute('INSERT INTO receipts VALUES (?,?)', (rid_a, 1.0))
            rc.close()

            now = 1.0 + STALL_SECONDS + 10
            status2 = work_status(root2, now=now)
            alerts2 = {a['id']: a['reason'] for a in status2['alerts']}
            assert alerts2.get(rid_a) == 'awaiting_send', 'ready_for_send after stall must report awaiting_send'

            # within stall window: no alert emitted (still progressing)
            status3 = work_status(root2, now=1.0 + 10)
            alerts3 = {a['id']: a['reason'] for a in status3['alerts']}
            assert rid_a not in alerts3, 'fresh progress within stall window must not alert'

        # --- work_status(): empty root with no receipts db ---
        with tempfile.TemporaryDirectory() as tmp3:
            root3 = Path(tmp3)
            empty_status = work_status(root3)
            assert empty_status == {'open': 0, 'alerts': []}, 'missing receipts db must yield empty status'

    print('selftest ok')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['list', 'ack'])
    parser.add_argument('--id')
    parser.add_argument('--test-root', type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    if args.test_root:
        root = args.test_root.resolve()
        if not (root / '.callback-test-root').is_file():
            parser.error('test root requires the synthetic fixture marker')
    if args.command == 'ack':
        if not args.id:
            parser.error('ack requires --id')
        print(json.dumps({'received': acknowledge(root, args.id)}))
    else:
        print(json.dumps({'version': 1, 'requests': pending(root), 'work': work_status(root)}))


if __name__ == '__main__':
    import sys
    if '--selftest' in sys.argv:
        try:
            selftest()
        except Exception as exc:
            print(json.dumps({'error_type': type(exc).__name__}))
            raise SystemExit(1)
        raise SystemExit(0)
    try:
        main()
    except Exception as exc:
        print(json.dumps({'error_type': type(exc).__name__}))
        raise SystemExit(1)
