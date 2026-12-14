"""Evidence-only case recovery and bounded ownership by existing workflows.

No models, private report reads, job launches, approval edits or sends. Job status
is not proof of client delivery. Only explicitly mapped whole-job failures can
be reconciled; a monitor naming an unrelated problem is not a job failure.
"""
import math
import re

DIRECT = {'stockdiscovery': 'stockdiscovery', 'environment_scan': 'environmentscan',
          'opinionai_review': 'opinionaireview'}
RENEWAL = {'foundation_renewal', 'foundation_renewal_cirrus', 'foundation_renewal_auto',
           'renewal_recovery'}
LEDGER = set(DIRECT.values()) | {'foundationrenewalauto'}
ROUTE_NOTE = 'CIRRUS repair worker: existing workflow owns follow-up; no duplicate job launched'
WINDOW = 72 * 3600


def job_for(case):
    if case.get('job') in DIRECT:
        return DIRECT[case['job']]
    if case.get('job') == 'jobs_check' and not case.get('private'):
        m = re.match(r'^\W*([\w.-]+)(?: \([^)]*\))?: 20\d\d-', case.get('sample', ''))
        if m and m[1] in DIRECT.values():
            return m[1]
    return None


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
        source = c.get('source')
        job = job_for(c)
        data = snapshots.get(source, {})
        row = data.get(job, {}) if job else {}
        stamp = epoch(row.get('last_run'))
        newer = (stamp is not None and math.isfinite(stamp)
                 and c.get('last', now) < stamp <= now)
        if newer and row.get('ok') is True:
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
