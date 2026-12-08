"""Synthetic MIME only: known decorative logo versus real task attachments."""
import hashlib
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch
import mail_attachment_handoff as M

class LogoTests(unittest.TestCase):
    def check_mail(self, data=b'known-logo', disposition='inline', referenced=True, extra=False):
        msg=EmailMessage();msg.set_content('Synthetic question')
        msg.add_alternative('<img src="cid:logo">' if referenced else '<p>question</p>', subtype='html')
        msg.get_payload()[1].add_related(data, maintype='image', subtype='png', cid='<logo>', disposition=disposition, filename='logo.png')
        if extra: msg.add_attachment(b'real-file', maintype='application', subtype='pdf', filename='request.pdf')
        with tempfile.TemporaryDirectory() as root:
            folder=Path(root)/'data/intake-lifecycle';folder.mkdir(parents=True)
            (folder/('a'*64+'.eml')).write_bytes(msg.as_bytes())
            with patch.object(M,'SIGNATURE_LOGOS',{hashlib.sha256(b'known-logo').hexdigest()}):
                result = M.inventory(root,'a'*64)
                import intake
                self.assertEqual(intake.attachment_names(msg), [a['name'] for a in result['attachments']])
                self.assertEqual([a['name'] for a in intake.attachment_info(msg)], [a['name'] for a in result['attachments']])
                return result

    def test_verified_inline_logo_excluded(self):
        self.assertEqual(self.check_mail(), {'state':'checked','attachments':[]})
    def test_screenshot_same_name_not_excluded(self):
        self.assertEqual(len(self.check_mail(data=b'screenshot')['attachments']),1)
    def test_known_logo_explicit_attachment_kept(self):
        self.assertEqual(len(self.check_mail(disposition='attachment')['attachments']),1)
    def test_unreferenced_image_kept(self):
        self.assertEqual(len(self.check_mail(referenced=False)['attachments']),1)
    def test_logo_does_not_hide_real_document(self):
        self.assertEqual(self.check_mail(extra=True)['attachments'],[{'name':'request.pdf','type':'application/pdf'}])

if __name__=='__main__':unittest.main()
