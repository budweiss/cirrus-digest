"""Read-only Sent Mail proof for delivered contact-list workbooks. Never resends.

S592: list_delivery ledgers a delivery and intake_lifecycle marks the request
sent_unverified, but nothing ever checked Sent Mail, so every list sent to a
client stayed a Skywarden incident until someone closed it by hand. Exactly one
Sent Mail copy (ledgered subject, client To, Buddy Cc, the workbook attached)
is the proof; anything else leaves the request unverified.
"""
import email
import hashlib
import imaplib
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path

from intake_maintenance import atomic


def matches(raw, sender, recipients, cc, subject, filename, after):
    import intake
    msg = email.message_from_bytes(raw)
    addresses = lambda name: {a.lower() for _, a in getaddresses(msg.get_all(name, []))}
    try:
        stamp = parsedate_to_datetime(msg.get('Date', ''))
    except (TypeError, ValueError):
        return False
    if stamp.tzinfo is None:
        if not msg.get('Date', '').endswith('-0000'):
            return False
        stamp = stamp.replace(tzinfo=timezone.utc)
    if stamp.timestamp() < after:
        return False
    return (addresses('From') == {sender.lower()}
            and bool(addresses('To') & {r.lower() for r in recipients})
            and cc.lower() in addresses('Cc')
            and intake.decode_hdr(msg.get('Subject', '')) == subject
            # S629: lesson-build emails carry no attachment (filename None).
            and (filename is None or any(part.get_filename() == filename for part in msg.walk())))


def verify(root, run_id, client, creds, connect=imaplib.IMAP4_SSL):
    import intake
    import list_delivery
    from runtime_config import load_sources
    row = list_delivery.delivered(run_id, Path(root) / 'logs/contact_lists')
    if not row or not row.get('subject') or not row.get('file') or row.get('client') != client:
        return None
    recipients = json.loads((Path(root) / 'config/intake_senders.json').read_text()).get(client, {}).get('emails') or []
    account = intake.find_account(load_sources(intake.CONFIG_PATH))
    if not recipients or not account:
        return None
    sent_at = datetime.fromisoformat(row['ts'])
    since = (sent_at - timedelta(days=1)).strftime('%d-%b-%Y')
    after = sent_at.timestamp() - 600   # ledger is written just after SMTP accepts
    proofs = []
    with connect(account['imap_server'], account.get('imap_port', 993), timeout=15) as mail:
        mail.login(account['address'], creds[account['credential_key']])
        if mail.select('"[Gmail]/Sent Mail"', readonly=True)[0] != 'OK':
            return None
        from client_mail_review import quoted
        uids = []
        for recipient in recipients:
            status, ids = mail.uid('search', None, 'SINCE', since, 'TO', quoted(recipient))
            if status != 'OK' or len(ids[0].split()) > 50:
                return None
            uids += [u for u in ids[0].split() if u not in uids]
        for uid in uids:
            status, info = mail.uid('fetch', uid, '(RFC822.SIZE)')
            size = re.search(rb'RFC822.SIZE (\d+)', b' '.join(x for x in info if isinstance(x, bytes))) if status == 'OK' else None
            if not size or int(size.group(1)) > 10_000_000:
                return None
            status, parts = mail.uid('fetch', uid, '(BODY.PEEK[])')
            raw = b''.join(x[1] for x in parts if isinstance(x, tuple)) if status == 'OK' else b''
            if not raw or len(raw) != int(size.group(1)):
                return None
            if matches(raw, account['address'], recipients, list_delivery.CC_ADDR,
                       row['subject'], row['file'], after):
                proofs.append({'uid': uid.decode(), 'raw_sha256': hashlib.sha256(raw).hexdigest()})
    if len(proofs) != 1:
        return None
    path = Path(root) / 'data/intake-lifecycle' / ('sent-contact-' + run_id + '.json')
    atomic(path, {'verified': True, 'sent_copies': 1, 'copies': proofs, 'contact_list_run': run_id,
                  'subject_sha256': hashlib.sha256(row['subject'].encode()).hexdigest(), 'file': row['file']})
    return str(path)


def _raw(date, from_addr, to_addrs, cc_addr, subject, filename):
    headers = (
        'From: ' + from_addr + '\r\n'
        'To: ' + ', '.join(to_addrs) + '\r\n'
        'Cc: ' + cc_addr + '\r\n'
        'Subject: ' + subject + '\r\n'
        'Date: ' + date + '\r\n'
    )
    body = 'body text\r\n'
    if filename:
        headers += 'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
        body = (
            '--B\r\n'
            'Content-Type: text/plain\r\n\r\n'
            'body text\r\n'
            '--B\r\n'
            'Content-Type: application/octet-stream\r\n'
            'Content-Disposition: attachment; filename="' + filename + '"\r\n\r\n'
            'binary\r\n'
            '--B--\r\n'
        )
    else:
        headers += '\r\n'
    return (headers + body).encode()


def selftest():
    sender = 'sender@example.com'
    recipients = ['client@example.com']
    cc = 'buddy@example.com'
    subject = 'Contact list for Acme'
    filename = 'contacts.xlsx'
    good_date = 'Mon, 17 Dec 2026 12:00:00 -0000'
    after = datetime(2026, 12, 17, 11, 0, 0, tzinfo=timezone.utc).timestamp()

    raw = _raw(good_date, sender, recipients, cc, subject, filename)
    assert matches(raw, sender, recipients, cc, subject, filename, after) is True, 'exact match should pass'

    raw_no_attach_needed = _raw(good_date, sender, recipients, cc, subject, None)
    assert matches(raw_no_attach_needed, sender, recipients, cc, subject, None, after) is True, (
        'filename=None (lesson-build emails) should pass without attachment')

    wrong_sender_raw = _raw(good_date, 'other@example.com', recipients, cc, subject, filename)
    assert matches(wrong_sender_raw, sender, recipients, cc, subject, filename, after) is False, (
        'wrong From should fail')

    wrong_recipient_raw = _raw(good_date, sender, ['nobody@example.com'], cc, subject, filename)
    assert matches(wrong_recipient_raw, sender, recipients, cc, subject, filename, after) is False, (
        'recipient not in To should fail')

    wrong_cc_raw = _raw(good_date, sender, recipients, 'someone-else@example.com', subject, filename)
    assert matches(wrong_cc_raw, sender, recipients, cc, subject, filename, after) is False, (
        'wrong Cc should fail')

    wrong_subject_raw = _raw(good_date, sender, recipients, cc, 'Different subject', filename)
    assert matches(wrong_subject_raw, sender, recipients, cc, subject, filename, after) is False, (
        'wrong Subject should fail')

    no_attachment_raw = _raw(good_date, sender, recipients, cc, subject, None)
    assert matches(no_attachment_raw, sender, recipients, cc, subject, filename, after) is False, (
        'missing expected attachment should fail')

    too_early_date = 'Mon, 17 Dec 2026 10:00:00 -0000'
    too_early_raw = _raw(too_early_date, sender, recipients, cc, subject, filename)
    assert matches(too_early_raw, sender, recipients, cc, subject, filename, after) is False, (
        'timestamp before after-cutoff should fail')

    non_utc_date = 'Mon, 17 Dec 2026 12:00:00 +0500'
    non_utc_raw = _raw(non_utc_date, sender, recipients, cc, subject, filename)
    assert matches(non_utc_raw, sender, recipients, cc, subject, filename, after) is False, (
        'non-UTC/non-zero-offset Date without -0000 suffix should fail')

    bad_date_raw = _raw('not a date', sender, recipients, cc, subject, filename)
    assert matches(bad_date_raw, sender, recipients, cc, subject, filename, after) is False, (
        'unparseable Date should fail, not raise')

    print('contact_delivery_evidence selftest OK')
    return True


if __name__ == '__main__':
    import sys
    if '--selftest' in sys.argv:
        sys.exit(0 if selftest() else 1)
