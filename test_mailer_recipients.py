"""Delivery truth for mailer.send.

S417: SMTP can accept a subset without raising; never report all delivered.
S737: once the server has taken the message (sendmail returned), a later
failure must not report the send as failed. Callers that retry on False or on
an exception would send a duplicate to the people who already have it (the
weekly SNOW report stamps a send only on success, so its catch-up re-sends).

These tests talk to a stand-in SMTP server on 127.0.0.1, so the real
smtplib dialogue runs, including the QUIT that `with smtplib.SMTP(...)`
sends on exit. Only STARTTLS and LOGIN are skipped (no TLS on a test socket).
"""
import smtplib
import socket
import threading
import unittest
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
                    say('250 stand-in')
                elif up.startswith('MAIL FROM'):
                    say(f'{self.mail_from_code} sender')
                elif up.startswith('RCPT TO'):
                    addr = cmd.split(':', 1)[1].strip().strip('<>')
                    say('550 no such user' if addr in self.refuse else '250 ok')
                elif up == 'DATA':
                    say('354 go ahead')
                    while f.readline() not in (b'.\r\n', b''):
                        pass
                    self.data_received = True
                    say('250 queued')
                elif up == 'RSET':
                    say('250 reset')
                elif up == 'QUIT':
                    say(f'{self.quit_code} bye')
                    return
                else:
                    say('502 not implemented')
        finally:
            conn.close()
            self.sock.close()


def _send(server, to, on_error='false', log=None):
    with patch.object(mailer, 'SMTP_SERVER', '127.0.0.1'), \
         patch.object(mailer, 'SMTP_PORT', server.port), \
         patch.object(mailer.smtplib, 'SMTP', _NoTLS):
        return mailer.send('sender@example.test', 'fake', to, 'test', 'body',
                           on_error=on_error, log=log, watch_promises=False)


class DeliveredMailIsNotReportedFailed(unittest.TestCase):
    def test_partial_refusal_reports_success_and_names_the_refused(self):
        server = StandInSMTP(refuse={'second@example.test'})
        logged = []
        ok = _send(server, ['first@example.test', 'second@example.test'],
                   on_error='raise', log=logged.append)
        self.assertIs(ok, True, 'a retry would re-send to first@')
        self.assertTrue(server.data_received)
        self.assertTrue(any('second@example.test' in l and 'REFUSED' in l
                            for l in logged), logged)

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
