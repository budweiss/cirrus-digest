"""Deterministic attachment inventory and file-work routing; no extraction or inference."""
import email
import hashlib
from email import policy
from pathlib import Path
import re

MAX_MIME_BYTES = 32 * 1024 * 1024
# Verified signature artwork; exact bytes only, never a size/name-based image exemption.
# Buddy approved the logo fix on December 8. No image content leaves the host.
SIGNATURE_LOGOS = frozenset({'51810bf233e09ad767de325cf864a86f6280bf3178cade29446be325fe55002a'})


def signature_logo(part, msg):
    if part.get_content_disposition() != 'inline' or part.get_content_type() != 'image/png':
        return False
    cid = str(part.get('Content-ID') or '').strip('<>')
    data = part.get_payload(decode=True)
    if not cid or not data or len(data) > 100 * 1024 or hashlib.sha256(data).hexdigest() not in SIGNATURE_LOGOS:
        return False
    for body in msg.walk():
        if body.get_content_type() == 'text/html' and not body.get_filename():
            html = body.get_content()
            if re.search(r'(?i)\bsrc\s*=\s*[\"\']cid:' + re.escape(cid) + r'[\"\']', html):
                return True
    return False


DOCUMENT_SUFFIXES = ('.docx', '.doc', '.pdf', '.odt', '.rtf', '.txt')


def attachment_parts(msg):
    """The parts that count as attachments; attachment_reader (S722) reads this same set."""
    return [p for p in msg.walk() if not p.is_multipart()
            and (p.get_filename() or p.get_content_disposition() == 'attachment')
            and not signature_logo(p, msg)]


def inventory(root, request_id):
    """Read the immutable original, not a body preview or conversation summary.

    Unknown evidence is distinct from a verified attachment-free message.
    Contents stay on the owning host; only names/types are retained internally.
    """
    if not re.fullmatch(r'[a-f0-9]{64}', request_id):
        raise ValueError('invalid request identity')
    path = Path(root) / 'data/intake-lifecycle' / (request_id + '.eml')
    try:
        if path.stat().st_size > MAX_MIME_BYTES:
            return {'state': 'mime_too_large', 'attachments': []}
        raw = path.read_bytes()
        msg = email.message_from_bytes(raw, policy=policy.default)
        if not raw or any(p.defects for p in msg.walk()):
            return {'state': 'mime_unreadable', 'attachments': []}
        attachments = [{'name': p.get_filename() or '', 'type': p.get_content_type()}
                       for p in attachment_parts(msg)]
        return {'state': 'checked', 'attachments': attachments}
    except (OSError, ValueError, TypeError):
        return {'state': 'mime_unavailable', 'attachments': []}


def route_document_work(rec, own_words, attachments):
    """Send explicit document-formatting asks to file work for every client.

    Preserve safety refusals and established resend/confirmation ownership.
    Never infer permission to send or pass attachment contents to a model.
    """
    if rec.get('status') == 'refused' or rec.get('kind') not in ('answer', 'feedback', 'build', 'research', 'deliverable'):
        return False
    text = own_words or ''
    if re.search(r'(?i)^\s*(?:how\s+(?:do|can|should)|explain\b|what\b)', text):
        return False
    document = any(a.get('name', '').lower().endswith(DOCUMENT_SUFFIXES)
                   or a.get('type') in ('application/pdf', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
                   for a in attachments)
    action = re.search(r'(?i)\b(?:format|reformat|typeset|convert|lay\s+out)\b', text)
    output = re.search(r'(?i)\b(?:send|give|return|deliver)\b[^.!?\n]{0,120}\b(?:word|docx)\b', text)
    target = document or re.search(r'(?i)\b(?:microsoft\s+word|word\s+(?:document|format)|docx|manuscript|book)\b', text)
    if not ((action and target) or output):
        return False
    rec['kind'] = 'deliverable'
    rec['document_build'] = 'document formatting requires file worker'
    return True
