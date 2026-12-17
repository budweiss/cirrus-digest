#!/usr/bin/env python3
"""S767 (Buddy, 12-17, "Set them up"): find code that was changed on a box and
never committed, and say who changed it.

On 12-16 at 21:39 the installed ~/model-serving/fleet/fleet_controller.py on
cumulus1 was edited over SSH with CIRRUS's key. No program on either Mac kept a
record of doing it, and the wrap noticed it only by chance. auditd now records
every write to the code folders (audit/cowork-code-*.rules); this reads them.

  code_drift.py report   this box's installed files and who last wrote each,
                         as JSON. Read-only. On cumulus2 it is the forced
                         command of the code-drift-read@cumulus1 key.
  code_drift.py check    cumulus1, hourly (cowork-code-drift.timer). Flags any
                         installed file on cumulus1 or cumulus2 whose name is a
                         repo file but whose content git has never seen, and
                         any code file edited in the checkout. Ledger row
                         "codedrift"; details in logs/code-drift/latest.json.

Content that git has seen is not flagged even when it is old: that is an
undeployed version, which deploy_drift.sh reports at wrap. Never copy the
checkout over a flagged file; commit its change first (T251).

Traps: ausearch needs --input-logs off a terminal (T256); login session numbers
repeat after a restart (T257).
"""
import hashlib, json, os, re, socket, subprocess, sys, time
from pathlib import Path

HOME = Path('/home/buddy')
CHECKOUT = HOME / 'cirrus-digest'
ROOTS = {
    'cumulus1': [HOME / 'model-serving/fleet', Path('/opt/cumulus-supervisor/app'),
                 Path('/usr/local/sbin')],
    'cumulus2': [HOME / 'model-serving' / d for d in
                 ('fleet', 'tailscale-heal', 'boot-recovery', 'auto-update', 'code-drift')],
}
C2_REPORT = ['ssh', '-i', str(HOME / '.ssh/code_drift_c2'), '-o', 'IdentitiesOnly=yes',
             '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', 'buddy@192.168.100.11', 'report']
# The checkout also holds files the box owns and rewrites (the SNOW baseline, the
# alopecia hypothesis state), so only code there is checked.
CODE_SUFFIXES = ('.py', '.sh', '.service', '.timer', '.conf', '.rules', '.sudoers', '.plist')
KEY_NAMES = {'SHA256:jrcOPcmIcSIYIdEIgMRovJsABb0srasY7Vg5eb/CvZc': 'MacBook key',
             'SHA256:GC0u66FXkZKRbTW0rgmGcnsHoXhPG8VUaqrjuKUwK7k': 'CIRRUS key'}
NO_LOGIN = '4294967295'                                  # auid of a service, timer or boot
NEW_SESSION = '8d45620c1a4348dbb17410da57c60c66'         # systemd-logind "New session"
EVIDENCE = 'logs/code-drift/latest.json'
MAX_BYTES = 5 * 1024 * 1024


def _run(argv, stdin=None):
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=120)


def blob(data):
    """git's object id for this content, the same as `git hash-object`."""
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def installed(roots, run=_run):
    """{path: {blob, mtime}} for the regular files directly in each root."""
    files = {}
    for root in roots:
        try:
            entries = [(e.path, e.stat().st_mtime) for e in os.scandir(root)
                       if e.is_file(follow_symlinks=False) and e.stat().st_size <= MAX_BYTES]
        except FileNotFoundError:
            continue
        except PermissionError:                          # /opt/cumulus-supervisor/app
            out = run(['sudo', '-n', 'find', str(root), '-maxdepth', '1', '-type', 'f',
                       '-size', '-%dk' % (MAX_BYTES // 1024), '-printf', '%T@ %p\\n']).stdout
            entries = [(p, float(t)) for t, p in (l.split(' ', 1) for l in out.splitlines() if ' ' in l)]
        for path, mtime in entries:
            try:
                data = Path(path).read_bytes()
            except PermissionError:
                r = subprocess.run(['sudo', '-n', 'cat', path], capture_output=True, timeout=60)
                if r.returncode:
                    continue
                data = r.stdout
            files[path] = {'blob': blob(data), 'mtime': int(mtime)}
    return files


# ── audit records ────────────────────────────────────────────────────────────
REC = re.compile(r'^type=(\w+) msg=audit\((\d+\.\d+):(\d+)\): ?(.*)$')
FIELD = re.compile(r'(\w+)=("[^"]*"|\S+)')
TEXT_FIELDS = ('name', 'cwd', 'comm', 'exe', 'proctitle')   # unquoted means hex


def _value(key, raw):
    if raw.startswith('"'):
        return raw.strip('"')
    if key in TEXT_FIELDS and re.fullmatch(r'(?:[0-9A-Fa-f]{2})+', raw):
        return bytes.fromhex(raw).replace(b'\0', b' ').decode('utf-8', 'replace').strip()
    return raw


def parse_audit(text):
    """Raw ausearch output -> one dict per event (a syscall and its records)."""
    events = {}
    for line in text.splitlines():
        m = REC.match(line)
        if not m:
            continue
        kind, stamp, serial, rest = m.groups()
        fields = {k: _value(k, v) for k, v in FIELD.findall(rest.split('\x1d')[0])}
        e = events.setdefault(serial, {'time': float(stamp), 'paths': [], 'cwd': '/'})
        if kind == 'SYSCALL':
            e.update({k: fields.get(k) for k in ('pid', 'ppid', 'auid', 'ses', 'comm', 'exe')})
        elif kind == 'CWD':
            e['cwd'] = fields.get('cwd') or '/'
        elif kind == 'PATH' and fields.get('nametype') != 'PARENT' and fields.get('name'):
            e['paths'].append((fields['name'], fields.get('nametype')))
        elif kind == 'PROCTITLE':
            e['command'] = fields.get('proctitle', '')
    return list(events.values())


def latest_writes(events, paths):
    """{path: event} with the most recent event that wrote (did not delete) it."""
    wanted, found = set(paths), {}
    for e in events:
        for name, nametype in e['paths']:
            p = os.path.normpath(os.path.join(e['cwd'], name))
            if p in wanted and nametype != 'DELETE' and e['time'] >= found.get(p, {}).get('time', 0):
                found[p] = e
    return found


def redact(command):
    """A command line safe to keep in evidence: long token-like words removed."""
    command = re.sub(r'(?i)\b(token|secret|passw(?:or)?d|api[_-]?key|authorization|bearer)\b(\S*?)[=:\s]+\S+',
                     r'\1\2 [redacted]', command or '')
    words = []
    for w in command.split(' '):
        core = w.strip('"\'')
        if (len(core) >= 32 and not core.startswith('/') and re.fullmatch(r'[A-Za-z0-9+/=_-]+', core)
                and re.search(r'\d', core) and re.search(r'[A-Za-z]', core)):
            w = '[redacted]'
        words.append(w)
    return ' '.join(words)[:240]


# ── who: audit session -> SSH login ──────────────────────────────────────────
def _fingerprint(b64):
    import base64
    digest = hashlib.sha256(base64.b64decode(b64)).digest()
    return 'SHA256:' + base64.b64encode(digest).decode().rstrip('=')


def key_name(fp, authorized=HOME / '.ssh/authorized_keys'):
    if fp in KEY_NAMES:
        return KEY_NAMES[fp]
    try:
        lines = Path(authorized).read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split()
        for i, part in enumerate(parts):
            if part.startswith(('ssh-', 'ecdsa-')) and i + 1 < len(parts):
                try:
                    if _fingerprint(parts[i + 1]) == fp:
                        comment = ' '.join(parts[i + 2:])
                        return comment if comment and not re.search(r'@\S+\.[a-z]{2,}$', comment) else 'listed key (no name)'
                except Exception:
                    pass
    return 'UNKNOWN key ' + fp


ACCEPTED = re.compile(r'Accepted (\w+) for (\S+) from (\S+) port \d+ \w+(?:: (\S+) (\S+))?')


def login(event, run=_run, authorized=HOME / '.ssh/authorized_keys'):
    """How the writer got onto the box. Session numbers repeat after a restart
    (cumulus1 has five session 10143s), so take the newest one that started
    before the write."""
    auid, ses = event.get('auid'), event.get('ses')
    if not ses or auid in (None, NO_LOGIN) or ses == NO_LOGIN:
        return {'via': 'no login (a service, timer or boot job)'}
    starts = []
    for line in run(['sudo', '-n', 'journalctl', '-o', 'json', '--no-pager',
                     'MESSAGE_ID=' + NEW_SESSION, 'SESSION_ID=' + ses]).stdout.splitlines():
        try:
            d = json.loads(line)
            starts.append((int(d['__REALTIME_TIMESTAMP']) / 1e6, d.get('LEADER')))
        except (ValueError, KeyError):
            continue
    starts = [s for s in starts if s[0] <= event['time'] + 1 and s[1]]
    if not starts:
        return {'via': 'login session %s (start not in the journal)' % ses}
    began, leader = max(starts)
    for line in run(['sudo', '-n', 'journalctl', '-o', 'json', '--no-pager', '_PID=' + leader,
                     '--since', '@%d' % (began - 120), '--until', '@%d' % (began + 5)]).stdout.splitlines():
        try:
            m = ACCEPTED.search(json.loads(line).get('MESSAGE', ''))
        except ValueError:
            continue
        if m:
            fp = m.group(5) or ''
            return {'via': 'SSH', 'from': m.group(3), 'method': m.group(1),
                    'key': key_name(fp, authorized) if fp else m.group(1), 'fingerprint': fp}
    return {'via': 'login session %s (not SSH)' % ses}


def writes(paths, run=_run, authorized=HOME / '.ssh/authorized_keys'):
    """{path: who last wrote it} from the audit log, for the paths asked about."""
    r = run(['sudo', '-n', 'ausearch', '--input-logs', '-k', 'cowork-code', '--start', 'week-ago', '--raw'])
    found, out = latest_writes(parse_audit(r.stdout), paths), {}
    for path, e in found.items():
        out[path] = {'time': int(e['time']), 'comm': e.get('comm'), 'exe': e.get('exe'),
                     'pid': e.get('pid'), 'ppid': e.get('ppid'),
                     'command': redact(e.get('command', '')), 'login': login(e, run, authorized)}
    return out


def report(host=None, run=_run, roots=None):
    host = host or socket.gethostname()
    files = installed(roots if roots is not None else ROOTS.get(host, []), run)
    return {'host': host, 'at': int(time.time()), 'files': files, 'writes': writes(list(files), run)}


# ── check (cumulus1) ─────────────────────────────────────────────────────────
def _who(w):
    if not w:
        return 'no audit record (written before recording began, or rotated out)'
    when = time.strftime('%m-%d %H:%M', time.localtime(w['time']))
    lg = w['login']
    how = ('via SSH (%s from %s)' % (lg['key'], lg['from'])) if lg.get('via') == 'SSH' else lg['via']
    return 'last written %s by %s %s' % (when, w.get('comm') or '?', how)


def short(path):
    return str(path).replace(str(HOME) + '/', '~/')


def check(run=_run, checkout=CHECKOUT, roots=None, remote=None, record=None):
    """Returns (ok, note, findings) and records the ledger row."""
    problems, findings, hosts = [], [], {}
    hosts['cumulus1'] = report('cumulus1', run, roots)
    if remote is None:
        r = run(C2_REPORT)
        try:
            remote = json.loads(r.stdout)
        except ValueError:
            problems.append('could not read cumulus2 (%s)' % ((r.stderr or 'no output').strip().splitlines() or ['?'])[-1][:120])
    if remote:
        hosts['cumulus2'] = remote
    git = ['git', '-C', str(checkout)]
    tracked = {Path(p).name for p in run(git + ['ls-files']).stdout.splitlines()}
    candidates = [(h, p, i['blob']) for h, rep in hosts.items() for p, i in rep['files'].items()
                  if Path(p).name in tracked]
    answer = run(git + ['cat-file', '--batch-check'], stdin=''.join(b + '\n' for _, _, b in candidates)).stdout
    missing = {line.split()[0] for line in answer.splitlines() if line.endswith(' missing')}
    for h, p, b in candidates:
        if b in missing:
            findings.append({'host': h, 'path': p, 'what': 'content never committed',
                             'written': hosts[h]['writes'].get(p)})
    edited = [str(Path(checkout) / line[3:]) for line in
              run(git + ['status', '--porcelain', '--untracked-files=no']).stdout.splitlines()
              if line[:2].strip() and line.endswith(CODE_SUFFIXES)]
    if edited:
        who = writes(edited, run)
        findings += [{'host': 'cumulus1', 'path': p, 'what': 'edited in the checkout, not committed',
                      'written': who.get(p)} for p in edited]
    n = len(candidates)
    if findings:
        problems += ['%s %s: %s; %s' % (f['host'], short(f['path']), f['what'], _who(f['written']))
                     for f in findings]
        problems.append('Commit the change to cirrus-repo; do not copy the checkout over it (T251). '
                        'Details: ' + EVIDENCE)
    ok = not problems
    note = ('no uncommitted code on %s (%d installed files checked, checkout code clean)'
            % (' or '.join(hosts), n)) if ok else ' | '.join(problems)
    evidence = Path(checkout) / EVIDENCE
    evidence.parent.mkdir(parents=True, exist_ok=True)
    tmp = evidence.with_suffix('.tmp')
    tmp.write_text(json.dumps({'at': int(time.time()), 'ok': ok, 'note': note, 'findings': findings,
                               'checked': {h: len(rep['files']) for h, rep in hosts.items()}}, indent=2))
    os.replace(tmp, evidence)
    if record is None:
        sys.path.insert(0, str(checkout))
        import job_status
        record = job_status.record
    record('codedrift', ok, note[:900])
    return ok, note, findings


if __name__ == '__main__':
    mode = (sys.argv[1:] or [''])[0]
    if mode == 'report':
        print(json.dumps(report()))
    elif mode == 'check':
        ok, note, _ = check()
        print(('OK ' if ok else 'FLAGGED ') + note)
    else:
        sys.exit('usage: code_drift.py report|check')
