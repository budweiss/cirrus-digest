"""S767: code_drift.py. Every test uses temp folders and a fake command runner."""
import base64, hashlib, json, tempfile, unittest
from pathlib import Path
from subprocess import CompletedProcess
import code_drift as cd

CIRRUS_FP = 'SHA256:GC0u66FXkZKRbTW0rgmGcnsHoXhPG8VUaqrjuKUwK7k'
GS = '\x1d'


def hexed(s):
    return s.encode().hex().upper()


def raw_event(stamp, serial, path, nametype='NORMAL', ses='7062', auid='1001', comm='python3',
              command='python3 -c edit', cwd='/home/buddy'):
    head = 'msg=audit(%s:%s):' % (stamp, serial)
    name = ('name=%s' % hexed(path)) if ' ' in path else ('name="%s"' % path)
    return '\n'.join([
        'type=SYSCALL %s arch=c00000b7 syscall=56 success=yes exit=3 items=2 ppid=10 pid=11 '
        'auid=%s uid=1001 ses=%s comm="%s" exe="/usr/bin/python3.12" key="cowork-code"%sAUID="buddy"'
        % (head, auid, ses, comm, GS),
        'type=CWD %s cwd="%s"' % (head, cwd),
        'type=PATH %s item=0 name="/home/buddy/model-serving/fleet/" nametype=PARENT' % head,
        'type=PATH %s item=1 %s inode=1 nametype=%s%sOUID="buddy"' % (head, name, nametype, GS),
        'type=PROCTITLE %s proctitle=%s' % (head, hexed(command).replace('20', '00', 1)),
    ])


def session_json(ses, when, leader):
    return json.dumps({'__REALTIME_TIMESTAMP': str(int(when * 1e6)), 'SESSION_ID': ses, 'LEADER': leader})


class Fake:
    """Answers the commands code_drift runs, by their first words."""
    def __init__(self, audit='', sessions=(), accepted=None, ls=(), missing=(), status='', remote=None):
        self.audit, self.sessions, self.accepted = audit, sessions, accepted or {}
        self.ls, self.missing, self.status, self.remote = ls, set(missing), status, remote
        self.calls = []

    def __call__(self, argv, stdin=None):
        self.calls.append(argv)
        out, err = '', ''
        if argv[:3] == ['sudo', '-n', 'ausearch']:
            # The real ausearch reads stdin, not the log, when it has no
            # terminal (T256), so without --input-logs it finds nothing.
            out = self.audit if '--input-logs' in argv else ''
        elif argv[:3] == ['sudo', '-n', 'journalctl'] and any(a.startswith('MESSAGE_ID=') for a in argv):
            ses = [a for a in argv if a.startswith('SESSION_ID=')][0].split('=')[1]
            out = '\n'.join(session_json(s, w, l) for s, w, l in self.sessions if s == ses)
        elif argv[:3] == ['sudo', '-n', 'journalctl']:
            pid = [a for a in argv if a.startswith('_PID=')][0].split('=')[1]
            out = json.dumps({'MESSAGE': self.accepted[pid]}) if pid in self.accepted else ''
        elif argv[0] == 'ssh':
            out, err = (json.dumps(self.remote), '') if self.remote is not None else ('', 'Permission denied (publickey).')
        elif 'ls-files' in argv:
            out = '\n'.join(self.ls)
        elif 'cat-file' in argv:
            out = ''.join('%s %s\n' % (b, 'missing' if b in self.missing else 'blob 10') for b in stdin.split())
        elif 'status' in argv:
            out = self.status
        return CompletedProcess(argv, 0, out, err)


class BlobTests(unittest.TestCase):
    def test_matches_git_hash_object(self):
        self.assertEqual(cd.blob(b'hello\n'), 'ce013625030ba8dba906f756967f9e9ca394464a')


class AuditParseTests(unittest.TestCase):
    def test_fields_command_and_parent_skipped(self):
        [e] = cd.parse_audit(raw_event('1797471546.100', '547', '/home/buddy/model-serving/fleet/fleet_controller.py',
                                       command='python3 -c edit it'))
        self.assertEqual(e['ses'], '7062')
        self.assertEqual(e['comm'], 'python3')
        self.assertEqual(e['command'], 'python3 -c edit it')
        self.assertEqual(e['paths'], [('/home/buddy/model-serving/fleet/fleet_controller.py', 'NORMAL')])

    def test_hex_name_and_relative_path(self):
        text = raw_event('1.0', '1', 'odd name.py', cwd='/home/buddy/model-serving/fleet')
        found = cd.latest_writes(cd.parse_audit(text), ['/home/buddy/model-serving/fleet/odd name.py'])
        self.assertIn('/home/buddy/model-serving/fleet/odd name.py', found)

    def test_latest_write_wins_and_delete_is_not_a_write(self):
        p = '/home/buddy/model-serving/fleet/fleet_controller.py'
        text = '\n'.join([raw_event('100.0', '1', p, comm='cp'), raw_event('200.0', '2', p, comm='python3'),
                          raw_event('300.0', '3', p, nametype='DELETE', comm='rm')])
        self.assertEqual(cd.latest_writes(cd.parse_audit(text), [p])[p]['comm'], 'python3')

    def test_canary_record_from_cumulus1(self):
        # The real 12-17 canary record, enriched part and all.
        line = ('type=SYSCALL msg=audit(1797526691.264:547): arch=c00000b7 syscall=56 success=yes exit=3 '
                'a0=ffffffffffffff9c items=2 ppid=1283868 pid=1283869 auid=1001 uid=1001 ses=10143 '
                'comm="bash" exe="/usr/bin/bash" subj=unconfined key="cowork-code"' + GS +
                'ARCH=aarch64 SYSCALL=openat AUID="buddy" UID="buddy"\n'
                'type=CWD msg=audit(1797526691.264:547): cwd="/home/buddy"\n'
                'type=PATH msg=audit(1797526691.264:547): item=1 name="/home/buddy/model-serving/fleet/.c" '
                'inode=4102907 nametype=CREATE cap_fp=0' + GS + 'OUID="buddy"')
        [e] = cd.parse_audit(line)
        self.assertEqual((e['ses'], e['exe'], e['paths']),
                         ('10143', '/usr/bin/bash', [('/home/buddy/model-serving/fleet/.c', 'CREATE')]))


class LoginTests(unittest.TestCase):
    def test_service_write_has_no_login(self):
        self.assertIn('no login', cd.login({'auid': cd.NO_LOGIN, 'ses': cd.NO_LOGIN, 'time': 5})['via'])

    def test_reused_session_number_takes_the_newest_before_the_write(self):
        # S767 trap: logind session numbers repeat after a restart. The oldest
        # session 10143 (another boot) came from CIRRUS; the real one, the
        # MacBook through the Cloudflare tunnel.
        run = Fake(sessions=[('10143', 1000.0, '111'), ('10143', 5000.0, '222'), ('10143', 9000.0, '333')],
                   accepted={'111': 'Accepted publickey for buddy from 192.168.0.202 port 1 ssh2: ED25519 ' + CIRRUS_FP,
                             '222': 'Accepted publickey for buddy from 127.0.0.1 port 2 ssh2: ED25519 '
                                    'SHA256:jrcOPcmIcSIYIdEIgMRovJsABb0srasY7Vg5eb/CvZc'})
        who = cd.login({'auid': '1001', 'ses': '10143', 'time': 6000.0}, run, authorized='/nonexistent')
        self.assertEqual((who['from'], who['key']), ('127.0.0.1', 'MacBook key'))

    def test_unknown_key_is_named_unknown(self):
        run = Fake(sessions=[('7', 10.0, '9')],
                   accepted={'9': 'Accepted publickey for buddy from 203.0.113.5 port 1 ssh2: ED25519 SHA256:zzzz'})
        who = cd.login({'auid': '1001', 'ses': '7', 'time': 20.0}, run, authorized='/nonexistent')
        self.assertEqual(who['key'], 'UNKNOWN key SHA256:zzzz')

    def test_listed_key_uses_its_comment_but_never_an_email(self):
        raw = b'\x00\x00\x00\x0bssh-ed25519' + b'k' * 36
        b64 = base64.b64encode(raw).decode()
        fp = 'SHA256:' + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip('=')
        with tempfile.TemporaryDirectory() as tmp:
            keys = Path(tmp) / 'authorized_keys'
            keys.write_text('restrict ssh-ed25519 %s tailscale-heal@cumulus1\n' % b64)
            self.assertEqual(cd.key_name(fp, keys), 'tailscale-heal@cumulus1')
            keys.write_text('ssh-ed25519 %s someone@example.com\n' % b64)
            self.assertEqual(cd.key_name(fp, keys), 'listed key (no name)')


class RedactTests(unittest.TestCase):
    def test_tokens_go_paths_stay(self):
        out = cd.redact('curl -H "Authorization: Bearer abc" --token=fixture0123456789abcdefABCDEF0123456789 '
                        '/home/buddy/model-serving/fleet/fleet_controller_and_a_long_name_here.py')
        self.assertNotIn('0123456789abcdef', out)
        self.assertNotIn('Bearer abc', out)
        self.assertIn('/home/buddy/model-serving/fleet/fleet_controller_and_a_long_name_here.py', out)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.installed = root / 'fleet'
        self.installed.mkdir()
        self.checkout = root / 'checkout'
        self.checkout.mkdir()
        (self.installed / 'fleet_controller.py').write_bytes(b'box edit\n')
        (self.installed / 'fleet_queue.py').write_bytes(b'old committed\n')
        (self.installed / 'fleet_controller.py.bak-x').write_bytes(b'backup\n')
        self.box_blob = cd.blob(b'box edit\n')
        self.recorded = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_check(self, run, remote=None):
        return cd.check(run, checkout=self.checkout, roots=[self.installed], remote=remote,
                        record=lambda *a: self.recorded.append(a))

    def test_the_12_16_edit_is_flagged_with_who(self):
        path = str(self.installed / 'fleet_controller.py')
        run = Fake(audit=raw_event('1797471546.0', '9', path, ses='55', comm='python3'),
                   sessions=[('55', 1797471545.0, '77')],
                   accepted={'77': 'Accepted publickey for buddy from 192.168.0.202 port 1 ssh2: ED25519 ' + CIRRUS_FP},
                   ls=['fleet_controller.py', 'fleet_queue.py', 'supervisor/x.py'], missing=[self.box_blob])
        ok, note, findings = self.run_check(run, remote={'host': 'cumulus2', 'files': {}, 'writes': {}})
        self.assertFalse(ok)
        self.assertEqual([Path(f['path']).name for f in findings], ['fleet_controller.py'])
        self.assertIn('content never committed', note)
        self.assertIn('via SSH (CIRRUS key from 192.168.0.202)', note)
        self.assertIn('do not copy the checkout over it', note)
        self.assertEqual(self.recorded[0][:2], ('codedrift', False))
        evidence = json.loads((self.checkout / cd.EVIDENCE).read_text())
        self.assertEqual(evidence['findings'][0]['written']['command'], 'python3 -c edit')

    def test_old_committed_versions_and_unrelated_files_pass(self):
        run = Fake(ls=['fleet_controller.py', 'fleet_queue.py'])
        ok, note, findings = self.run_check(run, remote={'host': 'cumulus2', 'files': {}, 'writes': {}})
        self.assertTrue(ok, note)
        self.assertIn('2 installed files checked', note)
        self.assertEqual(self.recorded[0][:2], ('codedrift', True))

    def test_cumulus2_finding_and_checkout_code_edit(self):
        remote = {'host': 'cumulus2', 'writes': {},
                  'files': {'/home/buddy/model-serving/fleet/fleet_worker.py': {'blob': 'f' * 40, 'mtime': 1}}}
        run = Fake(ls=['fleet_worker.py', 'fleet_controller.py', 'fleet_queue.py'], missing=['f' * 40],
                   status=' M job_status.py\n M snowbrief/ref/baseline-outlook.md\n M alopecia/hypothesis_state.json\n')
        ok, note, findings = self.run_check(run, remote=remote)
        self.assertFalse(ok)
        self.assertEqual(sorted((f['host'], Path(f['path']).name) for f in findings),
                         [('cumulus1', 'job_status.py'), ('cumulus2', 'fleet_worker.py')])
        self.assertIn('no audit record', note)

    def test_unreadable_cumulus2_is_a_failure_not_a_pass(self):
        ok, note, _ = self.run_check(Fake(ls=['fleet_queue.py']), remote=None)
        self.assertFalse(ok)
        self.assertIn('could not read cumulus2 (Permission denied (publickey).)', note)


if __name__ == '__main__':
    unittest.main()
