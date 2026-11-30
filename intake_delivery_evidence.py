"""Read-only exact Sent Mail proof for plain-text answer drafts. Never resend."""
import email
import hashlib
import imaplib
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses, parsedate_to_datetime
from pathlib import Path
from conversation_memory import Memory
from workflow_mail_sources import full_body_documents
from intake_maintenance import atomic

MAX_PROOF_BYTES=10_000_000


def headers_match(msg, sender, recipient, cc, subject, after):
    addresses=lambda name:{a.lower() for _,a in getaddresses(msg.get_all(name,[]))}
    import intake
    stamp=parsedate_to_datetime(msg.get('Date',''))
    if stamp.tzinfo is None and msg.get('Date','').endswith('-0000'):
        stamp=stamp.replace(tzinfo=timezone.utc)
    if not stamp.tzinfo or stamp.timestamp()<after:return False
    if addresses('From')!={sender.lower()} or recipient.lower() not in addresses('To') or cc.lower() not in addresses('Cc'):
        return False
    return intake.decode_hdr(msg.get('Subject',''))==subject


def body_matches(documents, body):
    normalize=lambda s:s.replace('\r\n','\n').strip()
    return any(normalize(value)==normalize(body) for value in documents)


def matches(raw, sender, recipient, cc, subject, body, after):
    msg=email.message_from_bytes(raw)
    if not headers_match(msg,sender,recipient,cc,subject,after):return False
    return body_matches(full_body_documents(msg).values(),body)


# S699: a hand-sent reply with ~16 MB of PDFs could not be proven, because anything over
# MAX_PROOF_BYTES was skipped. For a large multipart send, read only the top headers and the
# text body parts (IMAP BODYSTRUCTURE + BODY.PEEK[section]); attachments are never downloaded.
_TOKEN=re.compile(rb'\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|\{(\d+)\}$|([^\s()"]+))')


def _tokens(data):
    for item in data:
        text,literal=(item[0],item[1]) if isinstance(item,tuple) else (item,None)
        if not isinstance(text,bytes):continue
        pos=0
        while pos<len(text.rstrip()):
            m=_TOKEN.match(text,pos)
            if not m:raise ValueError('Unreadable BODYSTRUCTURE')
            pos=m.end()
            if m.group(1):yield '('
            elif m.group(2):yield ')'
            elif m.group(3) is not None:yield re.sub(rb'\\(.)',rb'\1',m.group(3))
            elif m.group(4):
                if literal is None or len(literal)!=int(m.group(4)):raise ValueError('Unreadable BODYSTRUCTURE')
                yield literal;literal=None
            else:yield None if m.group(5).upper()==b'NIL' else m.group(5)


def bodystructure(data):
    """The BODYSTRUCTURE of one FETCH response as nested lists (atoms and strings as bytes)."""
    tokens=iter(_tokens(data))
    for token in tokens:
        if isinstance(token,bytes) and token.upper()==b'BODYSTRUCTURE':break
    else:return None
    if next(tokens,None)!='(':return None
    stack=[[]]
    for token in tokens:
        if token=='(':stack.append([])
        elif token==')':
            done=stack.pop()
            if not stack:return done
            stack[-1].append(done)
        else:stack[-1].append(token)
    return None


def _leaves(node, prefix=''):
    if isinstance(node[0],list):
        children=[]
        for child in node:
            if not isinstance(child,list):break
            children.append(child)
        for n,child in enumerate(children,1):
            yield from _leaves(child,(prefix+'.' if prefix else '')+str(n))
    else:
        yield prefix or '1',node


def _section(mail, uid, section):
    status,parts=mail.uid('fetch',uid,'(BODY.PEEK[%s])'%section)
    if status!='OK':return None
    return b''.join(x[1] for x in parts if isinstance(x,tuple))


def large_send_documents(mail, uid):
    """(top headers, text body documents) of a large multipart send, or None if not provable."""
    status,data=mail.uid('fetch',uid,'(BODYSTRUCTURE)')
    if status!='OK':return None
    tree=bodystructure(data)
    if not tree or not isinstance(tree[0],list):return None
    header=_section(mail,uid,'HEADER')
    if not header:return None
    name=lambda value:(value or b'').decode('ascii','replace').lower()
    documents=[]
    for section,leaf in _leaves(tree):
        kind=name(leaf[0])+'/'+name(leaf[1])
        # email's walk() reads inside an attached message; keep that case out of the partial proof.
        if kind=='message/rfc822' or leaf[0] is None:return None
        if kind not in ('text/plain','text/html'):continue
        head=_section(mail,uid,section+'.MIME')
        if not head:return None
        head=head.rstrip(b'\r\n')+b'\r\n\r\n'
        part=email.message_from_bytes(head)
        if part.get_filename() or part.get_content_disposition()=='attachment':continue
        size=int(leaf[6])
        if size>MAX_PROOF_BYTES:return None
        raw=_section(mail,uid,section)
        if raw is None or len(raw)!=size:return None
        part=email.message_from_bytes(head+raw)
        decoded=part.get_payload(decode=True)
        if decoded is None:raise ValueError('Body could not be decoded')
        if part.defects:raise ValueError('Malformed MIME evidence')
        documents.append(decoded.decode(part.get_content_charset() or 'utf-8'))
    return header,documents


def verify(root, rec, creds):
    request_id=(rec.get('solved') or {}).get('request_id')
    if not request_id:return None
    row=Memory(root).get(request_id)
    if not row or not row['answer']:return None
    import intake
    import task_solver
    from runtime_config import load_sources
    account=intake.find_account(load_sources(intake.CONFIG_PATH))
    subject=rec.get('original_subject') or rec['title']
    if not subject.lower().startswith('re:'):subject='Re: '+subject
    since=(datetime.fromtimestamp(row['created'])-timedelta(days=1)).strftime('%d-%b-%Y')
    proofs=[]
    with imaplib.IMAP4_SSL(account['imap_server'],account.get('imap_port',993),timeout=15) as mail:
        mail.login(account['address'],creds[account['credential_key']])
        if mail.select('"[Gmail]/Sent Mail"',readonly=True)[0]!='OK':return None
        from client_mail_review import quoted
        status,ids=mail.uid('search',None,'SINCE',since,'TO',quoted(rec['from_email']))
        if status!='OK' or len(ids[0].split())>50:return None
        for uid in ids[0].split():
            status,info=mail.uid('fetch',uid,'(RFC822.SIZE)')
            if status!='OK':return None
            size=re.search(rb'RFC822.SIZE (\d+)',b' '.join(x for x in info if isinstance(x,bytes)))
            if not size:return None
            # S686: one large send to the client (a 3.7 MB book with cover art) made every
            # proof in that client's window fail. Up to 10 MB, read the whole message.
            if int(size.group(1))>MAX_PROOF_BYTES:
                # S699: above it, read headers and text parts only; skip, never abort, if unreadable.
                try:found=large_send_documents(mail,uid)
                except ValueError:found=None
                if not found:continue
                header,documents=found
                if (headers_match(email.message_from_bytes(header),account['address'],rec['from_email'],
                                  task_solver.CC_ADDR,subject,row['created'])
                        and body_matches(documents,row['answer'])):
                    proofs.append({'uid':uid.decode(),'size':int(size.group(1)),'read':'headers_and_text_parts',
                                   'header_sha256':hashlib.sha256(header).hexdigest()})
                continue
            status,parts=mail.uid('fetch',uid,'(BODY.PEEK[])')
            if status!='OK':return None
            raw=b''.join(x[1] for x in parts if isinstance(x,tuple))
            if not raw or len(raw)!=int(size.group(1)):return None
            if matches(raw,account['address'],rec['from_email'],task_solver.CC_ADDR,subject,row['answer'],row['created']):
                proofs.append({'uid':uid.decode(),'raw_sha256':hashlib.sha256(raw).hexdigest()})
    if len(proofs)!=1:return None
    path=Path(root)/'data/intake-lifecycle'/('sent-'+request_id+'.json')
    atomic(path,{'verified':True,'sent_copies':1,'copies':proofs,'answer_request_id':request_id,
                 'answer_sha256':hashlib.sha256(row['answer'].encode()).hexdigest()})
    return str(path)
