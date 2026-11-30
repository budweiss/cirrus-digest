import unittest
from email.message import EmailMessage
from email.utils import formatdate
import time
from intake_delivery_evidence import matches

class Delivery(unittest.TestCase):
    def message(self, body='full answer', recipient='client@example.test', cc='owner@example.test', stamp=None):
        m=EmailMessage();m['From']='sender@example.test';m['To']=recipient
        m['Cc']=cc;m['Subject']='Re: request';m['Date']=formatdate(stamp or time.time(),localtime=False)
        m.set_content(body);return m.as_bytes()
    def match(self,raw):
        return matches(raw,'sender@example.test','client@example.test','owner@example.test','Re: request','full answer',time.time()-120)
    def test_full_body_and_all_parties(self):
        self.assertTrue(self.match(self.message()))
        for raw in (self.message(body='ack only'),self.message(recipient='wrong@example.test'),self.message(cc='wrong@example.test'),self.message(stamp=time.time()-3600)):
            self.assertFalse(self.match(raw))

    def test_a_large_send_in_the_window_does_not_block_proof(self):
        # S686: a 3.7 MB reply to Bill made verify() return None for every answer in his window.
        import tempfile
        from unittest import mock
        import intake_delivery_evidence as E
        answer = self.message()
        sizes = {b'1': 12_000_000, b'3': len(answer)}
        bodies = {b'2': self.message(body='a book with attachments'), b'3': answer}
        sizes[b'2'] = len(bodies[b'2'])
        class Box:
            def __init__(s, *a, **k): pass
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def login(s, *a): return 'OK', []
            def select(s, *a, **k): return 'OK', []
            def uid(s, cmd, *a):
                if cmd == 'search': return 'OK', [b'1 2 3']
                uid, what = a
                if what == '(RFC822.SIZE)': return 'OK', [b'%s (RFC822.SIZE %d)' % (uid, sizes[uid])]
                if uid == b'1' and what == '(BODYSTRUCTURE)':  # a lone 12 MB PDF: not provable, skipped
                    return 'OK', [b'1 (UID 1 BODYSTRUCTURE ("APPLICATION" "PDF" NIL NIL NIL "BASE64" 12000000 NIL NIL NIL NIL))']
                assert uid != b'1', 'oversized message must not be fetched'
                return 'OK', [(b'%s (BODY[] {%d}' % (uid, len(bodies[uid])), bodies[uid]), b')']
        row = {'answer': 'full answer', 'created': time.time() - 120}
        rec = {'solved': {'request_id': 'abc123'}, 'title': 'request', 'from_email': 'client@example.test'}
        account = {'imap_server': 'x', 'address': 'sender@example.test', 'credential_key': 'k'}
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(E.imaplib, 'IMAP4_SSL', Box), \
                mock.patch.object(E, 'Memory', lambda r: mock.Mock(get=lambda i: row)), \
                mock.patch('intake.find_account', return_value=account), \
                mock.patch('runtime_config.load_sources', return_value={}), \
                mock.patch('task_solver.CC_ADDR', 'owner@example.test'):
            receipt = E.verify(root, rec, {'k': 'placeholder'})
            self.assertTrue(receipt)
            self.assertIn("'uid': '3'", str(__import__('json').load(open(receipt))['copies']).replace('"', "'"))


def structure(part):
    """BODYSTRUCTURE text for a message, as an IMAP server renders it (test helper)."""
    q = lambda v: 'NIL' if v is None else '"%s"' % str(v).replace('\\', '\\\\').replace('"', '\\"')
    params = lambda d: '(' + ' '.join(q(k) + ' ' + q(v) for k, v in d) + ')' if d else 'NIL'
    if part.is_multipart():
        return '(' + ''.join(structure(c) for c in part.get_payload()) + ' ' + q(part.get_content_subtype().upper()) + \
            ' ' + params([('BOUNDARY', part.get_boundary())]) + ' NIL NIL NIL)'
    body = section_bytes(part)[1]
    main, sub = part.get_content_type().upper().split('/')
    ps = [(k.upper(), v) for k, v in part.get_params()[1:]]
    disp = part.get_content_disposition()
    dispo = '(%s %s)' % (q(disp.upper()), params([('FILENAME', part.get_filename())] if part.get_filename() else [])) if disp else 'NIL'
    lines = (' %d' % body.count(b'\r\n')) if main == 'TEXT' else ''
    return '(%s %s %s NIL NIL %s %d%s NIL %s NIL NIL)' % (q(main), q(sub), params(ps), q(part.get('Content-Transfer-Encoding', '7BIT').upper()),
                                                     len(body), lines, dispo)


def section_bytes(part):
    from email import policy
    raw = part.as_bytes(policy=policy.SMTP)
    head, _, body = raw.partition(b'\r\n\r\n')
    return head + b'\r\n\r\n', body


class LargeSend(unittest.TestCase):
    """S699: a hand-sent reply with ~16 MB of PDFs is proven from its headers and text parts."""
    def build(self, body='full answer', note='full answer'):
        from email.message import EmailMessage
        msg = EmailMessage(); msg['From'] = 'sender@example.test'; msg['To'] = 'client@example.test'
        msg['Cc'] = 'owner@example.test'; msg['Subject'] = 'Re: request'; msg['Date'] = formatdate(time.time(), localtime=False)
        msg.set_content(body)
        msg.add_alternative('<p>%s</p>' % body, subtype='html')
        msg.add_attachment(b'%PDF-1.7\n' + b'0' * 12_000_000, maintype='application', subtype='pdf', filename='interior "final".pdf')
        msg.add_attachment(note, filename='notes.txt')  # a text attachment is never the body
        return msg

    def verify(self, msg, copies=1):
        import tempfile
        from unittest import mock
        import intake_delivery_evidence as E
        from email import policy
        raw = msg.as_bytes(policy=policy.SMTP)
        self.assertGreater(len(raw), E.MAX_PROOF_BYTES)
        uids = [str(n + 1).encode() for n in range(copies)]
        fetched = []
        def part(section):
            node = msg
            for n in section.split('.'): node = node.get_payload()[int(n) - 1]
            return node
        class Box:
            def __init__(s, *a, **k): pass
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def login(s, *a): return 'OK', []
            def select(s, *a, **k): return 'OK', []
            def uid(s, cmd, *a):
                if cmd == 'search': return 'OK', [b' '.join(uids)]
                uid, what = a
                fetched.append(what)
                if what == '(RFC822.SIZE)': return 'OK', [b'%s (RFC822.SIZE %d)' % (uid, len(raw))]
                if what == '(BODYSTRUCTURE)':
                    text = ('%s (UID %s BODYSTRUCTURE %s)' % (uid.decode(), uid.decode(), structure(msg))).encode()
                    # Serve the PDF filename as an IMAP literal, as servers may.
                    name = b'"interior \\"final\\".pdf"'
                    head, found, tail = text.partition(name)
                    assert found
                    literal = b'interior "final".pdf'
                    return 'OK', [(head + b'{%d}' % len(literal), literal), tail]
                section = what[len('(BODY.PEEK['):-2]
                assert section, 'the whole large message must not be downloaded'
                if section == 'HEADER': data = section_bytes(msg)[0]
                elif section.endswith('.MIME'): data = section_bytes(part(section[:-5]))[0]
                else:
                    assert part(section).get_content_type() != 'application/pdf', 'attachment must not be downloaded'
                    data = section_bytes(part(section))[1]
                return 'OK', [(b'%s (UID %s BODY[%s] {%d}' % (uid, uid, section.encode(), len(data)), data), b')']
        row = {'answer': 'full answer', 'created': time.time() - 120}
        rec = {'solved': {'request_id': 'abc123'}, 'title': 'request', 'from_email': 'client@example.test'}
        account = {'imap_server': 'x', 'address': 'sender@example.test', 'credential_key': 'k'}
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(E.imaplib, 'IMAP4_SSL', Box), \
                mock.patch.object(E, 'Memory', lambda r: mock.Mock(get=lambda i: row)), \
                mock.patch('intake.find_account', return_value=account), \
                mock.patch('runtime_config.load_sources', return_value={}), \
                mock.patch('task_solver.CC_ADDR', 'owner@example.test'):
            receipt = E.verify(root, rec, {'k': 'placeholder'})
            from pathlib import Path
            data = __import__('json').loads(Path(receipt).read_text()) if receipt else None
        return data, fetched

    def test_large_multipart_send_is_proven_without_downloading_attachments(self):
        data, fetched = self.verify(self.build())
        self.assertTrue(data and data['verified'])
        self.assertEqual(data['copies'][0]['read'], 'headers_and_text_parts')
        self.assertNotIn('(BODY.PEEK[])', fetched)

    def test_large_send_still_needs_exact_body_and_one_copy(self):
        self.assertIsNone(self.verify(self.build(body='ack only'))[0])
        self.assertIsNone(self.verify(self.build(body='ack only', note='full answer'))[0])
        self.assertIsNone(self.verify(self.build(), copies=2)[0])
        wrong = self.build(); wrong.replace_header('Cc', 'wrong@example.test')
        self.assertIsNone(self.verify(wrong)[0])


if __name__=='__main__':unittest.main()
