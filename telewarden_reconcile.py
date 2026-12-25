"""Evidence-only case recovery and bounded ownership by existing workflows.

No models, private report reads, job launches, approval edits or sends. Job status
is not proof of client delivery. Only whole-job failures can be reconciled; a
monitor naming an unrelated problem is not a job failure.

S825: three kinds of whole-job failure are recognized: a DIRECT job, a jobs_check
line naming the job that failed or was overdue, and an OWN job's message sent while
its own ledger row said the run failed. Until then only DIRECT closed, so on 12-24
Buddy got four "Needs you" for a fault repaired the morning before.
"""
import math
import re

DIRECT = {'stockdiscovery': 'stockdiscovery', 'environment_scan': 'environmentscan',
          'opinionai_review': 'opinionaireview'}
RENEWAL = {'foundation_renewal', 'foundation_renewal_cirrus', 'foundation_renewal_auto',
           'renewal_recovery'}
# Jobs that message Buddy about their own failed run, by the ledger row they write.
OWN = {'model_health': 'modelhealth', 'intake': 'intake', 'access_check': 'accesscheck',
       'tailscale_heal': {'cirrus': 'tailscaleheal', 'cumulus1': 'tailscalehealcumulus'},
       'stockscorecard': 'stockscorecard', 'stockam': 'stockam', 'stockpm': 'stockpm',
       'personalopinion': 'personalopinion'}
REPORTED = re.compile(r'^\W*([\w.-]+)( \(CUMULUS\))?: 20\d\d-\S+ (?:FAILED|OVERDUE|failed, handled)\b')
OWN_FAILED = '): last run failed at '      # telewarden.explain(), written when the case opened
MAX_RECOVERIES = 3                         # in 14 days: then the case needs a cause, not a closing
ROUTE_NOTE = 'CIRRUS repair worker: existing workflow owns follow-up; no duplicate job launched'
WINDOW = 72 * 3600


def job_for(case):
    """(ledger row, host) whose later success ends this case, or (None, None)."""
    job, host = case.get('job'), case.get('source')
    if job in DIRECT:
        return DIRECT[job], host
    if job == 'jobs_check' and not case.get('private'):
        m = REPORTED.match(case.get('sample', ''))
        if m:
            return m[1], 'cumulus1' if m[2] else host
    if job in OWN and OWN_FAILED in case.get('explanation', ''):
        row = OWN[job]
        return (row.get(host) if isinstance(row, dict) else row), host
    return None, None


def recoveries(case, now):
    return sum(1 for h in case.get('history', []) if now - h.get('t', 0) <= 14 * 86400
               and str(h.get('note', '')).startswith('Verified later whole-job success'))


def active(case, now):
    route = case.get('workflow', {})
    return (case.get('status') == 'explained' and route.get('state') == 'pending'
            and route.get('until', 0) > now)


def apply(cases, snapshots, now, epoch, held=lambda c: False):
    for c in cases.values():
        if c.get('status') not in ('new', 'explained', 'needs-buddy', 'regressed'):
            continue
        # An explicit session hold or an active repair lease retains its owner.
        if c.get('worker_lease', {}).get('until', 0) > now:
            continue
        if held(c):
            continue
        job, source = job_for(c)
        data = snapshots.get(source, {})
        row = data.get(job, {}) if job else {}
        stamp = epoch(row.get('last_run'))
        newer = (stamp is not None and math.isfinite(stamp)
                 and c.get('last', now) < stamp <= now)
        if newer and row.get('ok') is True and recoveries(c, now) < MAX_RECOVERIES:
            c.update(status='verified', fixed_at=stamp)
            c.pop('quiet_at', None)
            c.pop('workflow', None)
            c['history'].append({'t': now, 'status': 'verified',
                'note': 'Verified later whole-job success on %s: %s at %s' %
                        (source, job, row['last_run'])})
            continue
        # Only the existing daily renewal process has automatic workflow ownership
        # in this version. Other private/client/security cases remain visible.
        if c.get('job') not in RENEWAL or c.get('private'):
            continue
        review = snapshots.get('cirrus', {}).get('foundationrenewalauto', {})
        checked = epoch(review.get('last_run'))
        route = c.get('workflow', {})
        if checked is None or not 0 <= now-checked <= 36*3600:
            if route and now - route.get('checked_at', 0) > 36*3600:
                route['state'] = 'stale'
                route['until'] = now
            continue
        if route:
            # Never reset the deadline merely because another check ran.
            route['checked_at'] = checked
            if now >= route['until']:
                route['state'] = 'overdue'
            continue
        c['workflow'] = {'name': 'foundationrenewalauto', 'host': 'cirrus',
                         'state': 'pending', 'assigned_at': now,
                         'checked_at': checked, 'until': now + WINDOW}
        c['status'] = 'explained'
        c['history'].append({'t': now, 'status': 'explained', 'note': ROUTE_NOTE})
