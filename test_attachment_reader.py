"""Synthetic files and temp roots only: local attachment reading in shadow mode (S722)."""
import hashlib
import io
import json
import shutil
import stat
import tempfile
import unittest
import zipfile
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import attachment_reader as R
import mail_attachment_handoff as M

RID = 'a' * 64
QUESTION = 'When does the roof warranty in the attached contract end?'
SECRET_LINE = 'The synthetic roof warranty ends on March 1, 2027.'


def docx(text):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as z:
        z.writestr('word/document.xml',
                   '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                   '<w:p><w:r><w:t>%s</w:t></w:r></w:p><w:p><w:r><w:t>Second</w:t><w:tab/><w:t>paragraph.</w:t>'
                   '</w:r></w:p></w:body></w:document>' % text)
    return buffer.getvalue()


def pdf(text):
    """A one-page PDF with a real text layer (or none, for a 'scanned' page)."""
    stream = ('BT /F1 12 Tf 72 720 Td (%s) Tj ET' % text).encode() if text else b''
    objs = [b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R '
            b'/Resources << /Font << /F1 5 0 R >> >> >>',
            b'<< /Length %d >>\nstream\n%s\nendstream' % (len(stream), stream),
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    out, offsets = b'%PDF-1.4\n', []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b'%d 0 obj\n%s\nendobj\n' % (n, body)
    xref = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objs) + 1)
    out += b''.join(b'%010d 00000 n \n' % o for o in offsets)
    return out + b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objs) + 1, xref)


class FakeLocal:
    def __init__(self, reply=None, error=None):
        self.calls, self.reply, self.error = [], reply, error

    def __call__(self, system, user, creds, **kwargs):
        self.calls.append(dict(kwargs, system=system, user=user, creds=creds))
        if self.error:
            raise self.error
        return self.reply or json.dumps({'status': 'answered', 'reply': 'It ends on March 1, 2027 (file 1).',
                                         'stuck_reason': ''}), 'vllm'


class Reader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / 'data/intake-lifecycle').mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def mail(self, *files, logo=None):
        msg = EmailMessage()
        msg.set_content(QUESTION)
        if logo is not None:
            msg.add_alternative('<p>question</p><img src="cid:logo">', subtype='html')
            msg.get_payload()[1].add_related(logo, maintype='image', subtype='png', cid='<logo>',
                                             disposition='inline', filename='logo.png')
        for data, maintype, subtype, name in files:
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
        (self.root / 'data/intake-lifecycle' / (RID + '.eml')).write_bytes(msg.as_bytes())

    def shadow(self, call, **kwargs):
        return R.shadow(self.root, RID, QUESTION, 'CUMULUS', {'vllm_model': 'gpt-oss:120b'}, call=call, **kwargs)

    def record(self):
        return json.loads((self.root / R.STATE / (RID + '.json')).read_text())

    def test_word_and_text_files_are_read_and_drafted_by_the_local_model_only(self):
        self.mail((docx(SECRET_LINE), 'application', 'vnd.openxmlformats-officedocument.wordprocessingml.document',
                   'synthetic-contract.docx'),
                  (b'Synthetic note: ask about the warranty.', 'text', 'plain', 'synthetic-note.txt'))
        call = FakeLocal()
        result = self.shadow(call)
        self.assertEqual((result['status'], result['files'], result['read'], result['draft']), ('drafted', 2, 2, 'answered'))
        sent = call.calls[0]
        self.assertEqual((sent['privacy'], sent['local_provider'], sent['task']), ('LOCAL_ONLY', 'vllm', R.TASK))
        self.assertIn(SECRET_LINE, sent['user'])
        self.assertIn('Second\tparagraph.', sent['user'])
        self.assertIn(QUESTION, sent['user'])
        self.assertIn('[Knowledge freshness', sent['system'])
        # What leaves the host is codes and counts: no file names, file text or draft.
        printed = json.dumps(result)
        for private in ('synthetic-contract', 'roof', 'March'):
            self.assertNotIn(private, printed)
        record = self.record()
        self.assertEqual(record['draft']['reply'], 'It ends on March 1, 2027 (file 1).')
        self.assertTrue(all('text' not in f for f in record['files']))
        self.assertEqual(stat.S_IMODE((self.root / R.STATE).stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.root / R.STATE / (RID + '.json')).stat().st_mode), 0o600)

    def test_each_request_is_read_once(self):
        self.mail((b'Synthetic text.', 'text', 'plain', 'a.txt'))
        call = FakeLocal()
        self.shadow(call)
        self.assertEqual(self.shadow(call), {'status': 'already_done'})
        self.assertEqual(len(call.calls), 1)

    def test_files_it_cannot_read_never_reach_a_model(self):
        self.mail((b'\x89PNG synthetic photo', 'image', 'jpeg', 'photo.jpg'),
                  (b'', 'text', 'plain', 'empty.txt'))
        call = FakeLocal()
        result = self.shadow(call)
        self.assertEqual((result['status'], result['read'], result['unread']), ('not_readable', 0, ['empty', 'unsupported_type']))
        self.assertEqual(call.calls, [])

    def test_unreadable_original_is_recorded_without_reading(self):
        (self.root / 'data/intake-lifecycle' / (RID + '.eml')).unlink(missing_ok=True)
        call = FakeLocal()
        self.assertEqual(self.shadow(call)['status'], 'mime_unavailable')
        self.assertEqual(call.calls, [])

    def test_signature_logo_is_not_read_as_a_file(self):
        self.mail((b'Synthetic text.', 'text', 'plain', 'a.txt'), logo=b'known-logo')
        with patch.object(M, 'SIGNATURE_LOGOS', {hashlib.sha256(b'known-logo').hexdigest()}):
            result = self.shadow(FakeLocal())
        self.assertEqual((result['files'], result['read']), (1, 1))

    def test_local_failure_is_recorded_and_never_sent_to_the_cloud(self):
        import llm_providers
        self.mail((b'Synthetic text.', 'text', 'plain', 'a.txt'))

        def cloud(*args, **kwargs):
            raise AssertionError('cloud model must never be called')
        real_call = llm_providers.call

        def guarded(provider, *args, **kwargs):
            if provider not in ('vllm', 'ollama'):
                cloud()
            return real_call(provider, *args, **kwargs)
        # Real call_local_first: no local endpoint configured, so the selected provider fails.
        with patch.object(llm_providers, 'escalate', cloud), patch.object(llm_providers, 'call', guarded):
            result = R.shadow(self.root, RID, QUESTION, 'CUMULUS', {'anthropic_api_key': 'synthetic'})
        self.assertEqual(result['status'], 'model_failed:ProviderError')
        self.assertEqual(self.record()['status'], 'model_failed:ProviderError')

    def test_only_local_providers_are_accepted(self):
        for provider in ('anthropic', 'openai', 'gemini'):
            with self.assertRaises(ValueError):
                self.shadow(FakeLocal(), provider=provider)

    def test_long_files_are_cut_to_fit_and_marked(self):
        self.mail((b'x' * 500, 'text', 'plain', 'long.txt'))
        call = FakeLocal(reply='plain words, not JSON')
        with patch.object(R, 'MAX_TEXT', 100):
            result = self.shadow(call)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['draft'], 'unstructured')
        self.assertIn('only the first part fits', call.calls[0]['user'])
        self.assertEqual(self.record()['files'][0]['sent_chars'], 100)

    def test_word_file_with_a_doctype_is_refused(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as z:
            z.writestr('word/document.xml', '<!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>')
        self.assertEqual(R.extract('a.docx', R.DOCX, buffer.getvalue()), ('unreadable', ''))
        self.assertEqual(R.extract('b.docx', R.DOCX, b'not a zip'), ('unreadable', ''))

    @unittest.skipUnless(shutil.which('pdftotext'), 'pdftotext not installed on this machine')
    def test_pdf_text_layer_is_read_and_a_scanned_page_is_not(self):
        status, text = R.extract('contract.pdf', 'application/pdf', pdf('Synthetic invoice total is 42 dollars'))
        self.assertEqual(status, 'read')
        self.assertIn('Synthetic invoice total is 42 dollars', text)
        self.assertEqual(R.extract('scan.pdf', 'application/octet-stream', pdf('')), ('no_text_layer', ''))
        self.assertEqual(R.extract('bad.pdf', 'application/pdf', b'not a pdf')[0], 'unreadable')


if __name__ == '__main__':
    unittest.main()
