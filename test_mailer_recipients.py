"""Delivery truth for mailer.send.

S417: SMTP can accept a subset without raising; never report all delivered.
S737: once the server has taken the message (DATA accepted), a later
failure must not report the send as failed. Callers that retry on False or on
an exception would send a duplicate to the people who already have it (the
weekly SNOW report stamps a send only on success, so its catch-up re-sends).
S747: every recipient, To and Cc, must be accepted BEFORE the message is
transmitted. One refusal is a failed send with nothing sent to anybody, so no
stamp or receipt is written and the retry cannot duplicate. Before S747 a
refused cc (Buddy on a client report) went missing while the send counted as
delivered.

These tests talk to a stand-in SMTP server on 127.0.0.1, so the real
smtplib dialogue runs, including the QUIT that `with smtplib.SMTP(...)`
sends on exit. Only STARTTLS and LOGIN are skipped (no TLS on a test socket).
"""
import os
import smtplib
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import mailer

_RealSMTP = smtplib.SMTP


class _NoTLS(_RealSMTP):
    """The real client, minus TLS and auth, for a plain test socket."""
    def starttls(self, *a, **k):
        return (220, b'ready')

    def login(self, *a, **k):
        return (235, b'ok')


class StandInSMTP:
    """A one-connection SMTP server with scripted replies."""

    def __init__(self, refuse=(), quit_code=221, mail_from_code=250):
        self.refuse = set(refuse)
        self.quit_code = quit_code
        self.mail_from_code = mail_from_code
        self.data_received = False
        self.data_count = 0
        self.rset_received = False
        self.rcpts = []
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        conn, _ = self.sock.accept()
        f = conn.makefile('rb')

        def say(line):
            conn.sendall(line.encode() + b'\r\n')

        say('220 stand-in ready')
        try:
            while True:
                line = f.readline()
                if not line:
                    return
                cmd = line.decode().strip()
                up = cmd.upper()
                if up.startswith(('EHLO', 'HELO')):
                    say('250-stand-in')
                    say('250 SIZE 10000000')
                elif up.startswith('MAIL FROM'):
                    say(f'{self.mail_from_code} sender')
                elif up.startswith('RCPT TO'):
                    addr = cmd.split(':', 1)[1].strip().strip('<>')
                    self.rcpts.append(addr)
                    say('550 no such user' if addr in self.refuse else '250 ok')
                elif up == 'DATA':
                    say('354 go ahead')
                    while f.readline() not in (b'.\r\n', b''):
                        pass
                    self.data_received = True
                    self.data_count += 1
                    say('250 queued')
                elif up == 'RSET':
                    self.rset_received = True
                    say('250 reset')
                elif up == 'QUIT':
                    say(f'{self.quit_code} bye')
                    return
                else:
                    say('502 not implemented')
        finally:
            conn.close()
            self.sock.close()


def _send(server, to, on_error='false', log=None, **kw):
    kw.setdefault('watch_promises', False)
    with patch.object(mailer, 'SMTP_SERVER', '127.0.0.1'), \
         patch.object(mailer, 'SMTP_PORT', server.port), \
         patch.object(mailer.smtplib, 'SMTP', _NoTLS):
        return mailer.send('sender@example.test', 'fake', to, 'test', 'body',
                           on_error=on_error, log=log, **kw)


CLIENT, OWNER = 'client@example.test', 'owner@example.test'


class EveryRecipientOrNobody(unittest.TestCase):
    def test_refused_cc_sends_nothing_and_returns_false(self):
        server = StandInSMTP(refuse={OWNER})
        logged = []
        ok = _send(server, [CLIENT], cc=OWNER, log=logged.append)
        self.assertIs(ok, False)
        self.assertEqual(server.rcpts, [CLIENT, OWNER])
        self.assertFalse(server.data_received, 'the client must not get it either')
        self.assertTrue(server.rset_received)
        self.assertTrue(any('FAILED' in l and OWNER in l for l in logged), logged)

    def test_refused_cc_raises_when_asked(self):
        server = StandInSMTP(refuse={OWNER})
        with self.assertRaises(smtplib.SMTPRecipientsRefused) as cm:
            _send(server, [CLIENT], cc=OWNER, on_error='raise')
        self.assertEqual(set(cm.exception.recipients), {OWNER})
        self.assertFalse(server.data_received)

    def test_refused_to_with_an_accepted_cc_also_sends_nothing(self):
        server = StandInSMTP(refuse={CLIENT})
        self.assertIs(_send(server, [CLIENT], cc=OWNER), False)
        self.assertFalse(server.data_received)

    def test_a_refusal_writes_no_receipt(self):
        server = StandInSMTP(refuse={OWNER})
        with patch('report_inventory.record_outbound') as receipt:
            ok = _send(server, [CLIENT], cc=OWNER, watch_promises=True,
                       client='test')
        self.assertIs(ok, False)
        receipt.assert_not_called()

    def test_all_accepted_sends_once_and_writes_the_receipt(self):
        server = StandInSMTP()
        with patch('report_inventory.record_outbound') as receipt:
            ok = _send(server, [CLIENT], cc=OWNER, watch_promises=True,
                       client='test')
        self.assertIs(ok, True)
        self.assertEqual(server.rcpts, [CLIENT, OWNER])
        self.assertEqual(server.data_count, 1)
        self.assertFalse(server.rset_received)
        receipt.assert_called_once()


# The weekly reports (SNOW, HOA, new development, SAM) run send_bid_email.py
# as a child process and stamp the send only when it exits 0. This runs the
# real script with send_digest stubbed out (the real one reads live
# credentials on import) and the stand-in server in place of Gmail.
_BID_HARNESS = """
import runpy, smtplib, sys, types
fake = types.ModuleType("send_digest")
fake.CREDS, fake.FROM_EMAIL, fake.FROM_PASS = {}, "sender@example.test", "fake"
sys.modules["send_digest"] = fake
class NoTLS(smtplib.SMTP):
    def starttls(self, *a, **k): return (220, b"ready")
    def login(self, *a, **k): return (235, b"ok")
smtplib.SMTP = NoTLS
import mailer
mailer.SMTP_SERVER, mailer.SMTP_PORT = "127.0.0.1", int(sys.argv[1])
mailer.resolve_client = lambda to, project="general", senders_path=None: (None, project)
sys.argv = ["send_bid_email.py"] + sys.argv[2:]
runpy.run_path("send_bid_email.py", run_name="__main__")
"""


def _run_bid_script(server):
    with tempfile.TemporaryDirectory() as td:
        body = Path(td) / 'body.txt'
        body.write_text('weekly report')
        env = dict(os.environ, HOME=td, CC_EMAIL=OWNER)
        return subprocess.run(
            [sys.executable, '-c', _BID_HARNESS, str(server.port), CLIENT,
             'Weekly report', str(body)],
            cwd=str(Path(__file__).resolve().parent), env=env,
            capture_output=True, text=True, timeout=60)


class WeeklyReportSendScript(unittest.TestCase):
    def test_refused_cc_exits_nonzero_so_nothing_is_stamped(self):
        server = StandInSMTP(refuse={OWNER})
        r = _run_bid_script(server)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn('SENT from', r.stdout)
        self.assertFalse(server.data_received)

    def test_all_accepted_exits_zero(self):
        server = StandInSMTP()
        r = _run_bid_script(server)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('SENT from', r.stdout)
        self.assertEqual(server.rcpts, [CLIENT, OWNER])
        self.assertEqual(server.data_count, 1)


class DeliveredMailIsNotReportedFailed(unittest.TestCase):
    def test_non_221_quit_after_delivery_is_still_success(self):
        server = StandInSMTP(quit_code=421)
        logged = []
        ok = _send(server, ['first@example.test'], on_error='raise',
                   log=logged.append)
        self.assertIs(ok, True)
        self.assertTrue(server.data_received)
        self.assertFalse(any('FAILED' in l for l in logged), logged)

    def test_failure_before_data_still_returns_false(self):
        server = StandInSMTP(mail_from_code=451)
        logged = []
        ok = _send(server, ['first@example.test'], log=logged.append)
        self.assertIs(ok, False)
        self.assertFalse(server.data_received)
        self.assertTrue(any('FAILED' in l for l in logged), logged)

    def test_failure_before_data_still_raises_when_asked(self):
        server = StandInSMTP(refuse={'first@example.test'})
        with self.assertRaises(smtplib.SMTPRecipientsRefused):
            _send(server, ['first@example.test'], on_error='raise')
        self.assertFalse(server.data_received)

    def test_clean_send_confirms_success(self):
        server = StandInSMTP()
        self.assertIs(_send(server, ['first@example.test',
                                     'second@example.test']), True)
        self.assertTrue(server.data_received)


if __name__ == '__main__':
    unittest.main()
