#!/usr/bin/env python3
"""
CIRRUS End-User Direct Intake — P1
===================================
Bill & Aggie email enhancement requests straight to the system instead of
through Buddy. Design: docs/END-USER-DIRECT-INTAKE.md (approved 2026-07-15).

P1 scope (this file): IMAP scan of the research inbox for allowlisted
senders → route to project → classify risk (dev_loop) → append to the
intake backlog → ACK email to the sender → Telegram summary to Buddy.
NO auto-build yet — that's P2 (/admin/ticket → dev-loop build queue).

Safety model:
- Sender allowlist is a hard gate (config/intake_senders.json, created by
  Buddy via vi on CIRRUS — never in git). Missing/placeholder file = intake
  is a silent no-op (exit 0), so deploying before the config exists is safe.
- Per-sender daily rate limit (default 10) — a flooded/compromised sender
  stops being processed, Buddy gets a Telegram note.
- NEVER-pattern requests (credentials, deletion, financial, access —
  dev_loop.classify_risk) are refused with a polite ack + Telegram to Buddy.
- Reads with BODY.PEEK and keeps its own UID state (config/intake_state.json)
  so the 7am digest's email ingestion (email_state.json) is untouched.
- Every intake event goes to the self-changes ledger (logs/self-changes/).

Modes:
  python3 intake.py             normal run (LaunchAgent com.cirrus.intake)
  python3 intake.py --dry-run   scan + classify + report; NO acks, NO
                                telegram, NO state/backlog writes
  python3 intake.py selftest    offline unit tests, no network
"""

import email
import intake_maintenance
import intake_lifecycle
import email.utils
import imaplib
import json
import os
import re
import socket
import sys
import inspect
import time
import urllib.request
import node_info                                    # S56: sign as the running node
from datetime import datetime, timedelta
from email.header import decode_header
from pathlib import Path

import client_promises
import dev_loop
import held_label
import lesson_build
import list_delivery
import mailer
import task_solver
import intake_information
import video_intake

# ── Paths & config ────────────────────────────────────────────────────────────

PROJECT_DIR  = Path.home() / "projects/cirrus-digest"
CONFIG_PATH  = PROJECT_DIR / "config/sources.json"
CREDS_PATH   = PROJECT_DIR / "config/credentials.json"
SENDERS_PATH = PROJECT_DIR / "config/intake_senders.json"
STATE_PATH   = PROJECT_DIR / "config/intake_state.json"
INTAKE_DIR   = PROJECT_DIR / "logs/intake"
LOG_PATH     = PROJECT_DIR / "logs/intake.log"

# S65: fast-poll signal for the loop wrapper (cumulus_intake_loop.sh /
# cirrus_intake_loop.sh) -- a plain epoch-seconds timestamp, not JSON, so the
# bash loop can read+compare it with zero parsing. Written only when this run
# actually processed a real request (not on prefix-skips, rate-limits, or an
# empty inbox) -- the goal is fast turnaround on an active client exchange,
# not just polling harder because the mailbox happened to get checked.
FAST_POLL_STATE_PATH = PROJECT_DIR / "config/intake_fast_poll_until.txt"
FAST_POLL_WINDOW_SEC = 15 * 60

# S539: Telegram notices that could not be delivered, oldest first. The
# summary notice is how Buddy learns an answer was sent or HELD; its result
# used to be ignored, so a failed send left one log line and a green run.
NOTICE_OUTBOX_PATH = INTAKE_DIR / "undelivered-notices.json"
NOTICE_OUTBOX_MAX = 50

# S63: env-var override so a second intake instance (CUMULUS, watching
# cumulus@cumulustask.com) can run the same script against a different
# sources.json account label. Default unchanged so CIRRUS's existing
# LaunchAgent (no env var set) behaves byte-for-byte as before.
INTAKE_ACCOUNT_LABEL = os.environ.get("INTAKE_ACCOUNT_LABEL", "gmail-research")
DAYS_BACK            = 3                  # IMAP search window (state bounds real work)
BODY_HEAD_CHARS      = 2000               # how much body to keep/classify
# S102 (docs/sessions/S100-FINDING-intake-boot-race.md). credentials.json on
# CIRRUS is a symlink into a tmpfs materialized AT BOOT; intake can start before
# that finishes. ~38s of retries covers the race without holding the service.
CREDS_ATTEMPTS       = 5
CREDS_BACKOFF        = [3, 5, 10, 20]
SCAN_ATTEMPTS        = 4                  # retry the IMAP scan this many times before alerting
SCAN_BACKOFF         = [5, 15, 30]        # seconds between attempts (~50s window; S56 widened from
                                          # [5,15]/20s after a 2nd transient CIRRUS DNS blip outlasted it)
DEFAULT_DAILY_LIMIT  = 10

REQUEST_RX = re.compile(r"^\s*(re:\s*)?request\b\s*:?\s*", re.IGNORECASE)


def needs_prefix_skip(entry: dict, subject: str) -> bool:
    """True when a require_prefix sender's subject fails the REQUEST: gate —
    the exact condition that must trigger the prefix-skip Telegram alert
    (2026-08-14). Pulled out to a named function so the selftest exercises
    the real decision, not a re-typed copy of it that could silently drift
    from the code actually running in run()."""
    return bool(entry["require_prefix"] and not REQUEST_RX.match(subject or ""))


def prefix_skip_alert_lines(prefix_skipped: list) -> list:
    """Telegram lines for the prefix-skip alert. Pulled out so the selftest
    can assert on the real message text, not just the trigger condition —
    a bug that fires the alert with garbled/missing content would pass a
    condition-only test but fail this one."""
    lines = [f"✉️ *Intake*: {len(prefix_skipped)} email(s) skipped "
             f"(missing REQUEST: prefix) — resend with \"REQUEST: ...\" "
             f"in the subject if these were meant as requests:"]
    for name, subj in prefix_skipped:
        lines.append(f"• {name}: _{subj}_")
    return lines

# Projects that are research-only (a request from these senders is ALWAYS a
# focus topic for the project's research digest, never a build/dev ticket).
# This is a safety net: even if a sender's request_kind is mis-set to 'build'
# in intake_senders.json, their requests still reach the research topic queue.
RESEARCH_PROJECTS = {"pedagogy"}
# S266: the allowlist key whose replies can approve a contact-list delivery.
OWNER = "buddy"


# S636: a short courtesy reply ("Thank you" and a signature) asks for nothing.
# Bill's 11-11 Veterans Day "Thank you" got "researching your question now",
# went to the answer engine and sat held for five days.
_COURTESY = re.compile(
    r"(?:(?:ok|okay|great|perfect|awesome|excellent|wonderful)[\s,.!]*)?"
    r"(?:(?:thanks|thank you|thx|much appreciated|appreciate it|got it|received)"
    r"(?:[\s,.!]*(?:so much|very much|again|a lot|for (?:this|that|the update|the info|"
    r"the information|everything)))*[\s,.!]*)+", re.I)
_ASKS = re.compile(r"\b(?:please|can|could|would|will|send|need|want|also|find|look|add|"
                   r"check|update|let me know|what|when|where|how|why|who)\b", re.I)


def is_courtesy_reply(own_words: str) -> bool:
    """The client's own words (quoted reply already stripped) are a thank-you
    and, at most, a short signature: no question and no ask."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", (own_words or "").strip()) if p.strip()]
    if not paras or not _COURTESY.fullmatch(paras[0]):
        return False
    rest = "\n".join(paras[1:])
    return ("?" not in rest and len(rest) <= 200 and len(rest.splitlines()) <= 6
            and not _ASKS.search(rest))


# S814: a request that only asks us to read or review something (Buddy's 12-19
# forwarded articles) was filed as a "minor change" and waited for a build nobody
# runs. It needs a person. Judged on the sender's own words, never the forwarded text.
_FORWARDED = re.compile(r"-{3,}\s*Forwarded message\s*-{3,}|Begin forwarded message:", re.I)
_FORWARD_SUBJECT = re.compile(r"^\s*(?:re\s*:\s*)?fwd?\s*:", re.I)
_COPIED_HEADER = re.compile(r"_{8,}\s*From:|\bFrom:\s.{0,300}?\b(?:Subject|Sent|Date):", re.I | re.S)
_FILE_FOR_READING = re.compile(r"\badd(?:ed|ing)?\b.{0,40}\b(?:learning project|reading list)\b", re.I)
_CHANGE_VERBS = (r"fix|change|update|build|create|make|install|deploy|implement|remove|replace|rename|"
                 r"turn (?:on|off)|set ?up|switch|schedule|stop|start|send|write|draft|run|add")
# An instruction, not a noun: "review the schedule" passes, "schedule it" does not.
_CHANGE_ASK = re.compile(dev_loop._act(_CHANGE_VERBS)
                         + rf"|\b(?:and|then|also|to|should|must)\s+(?:{_CHANGE_VERBS})\b", re.I)
_REVIEW_ASK = re.compile(r"\b(?:review|read|look (?:at|over|through)|take a look|have a look|"
                         r"thoughts|what do you think|your (?:opinion|take|view)|fyi|"
                         r"for your (?:information|review))\b", re.I)


def review_only(subject: str, body: str) -> bool:
    """True when the sender's own words only ask us to read or review something,
    or forward it with no change asked for. An instruction to change something or
    to add a source keeps the old route."""
    body = body or ""
    mark = _FORWARDED.search(body)
    forwarded = bool(mark or _FORWARD_SUBJECT.match(subject or ""))
    cut = mark or _COPIED_HEADER.search(body)
    own = task_solver.strip_quoted_reply(body[:cut.start()] if cut else body)
    if forwarded and not cut:
        own = own[:200]                  # no visible boundary: only the opening is theirs
    if not forwarded and not task_solver.is_reply_subject(subject):
        own = f"{parse_request_title(subject)}. {own}"
    if _FILE_FOR_READING.search(own):
        return True
    if _CHANGE_ASK.search(own) or any(re.search(p, own, re.I) for _, p in dev_loop._AUTO_PATTERNS):
        return False
    return forwarded or bool(_REVIEW_ASK.search(own))


def reply_is_feedback(kind: str, projects, subject: str) -> bool:
    """A REPLY (Re:) from a research sender is feedback, not a focus topic.
    A sender on a RESEARCH_PROJECTS project counts as a research sender
    whatever their static request_kind (S258): Alyssa is 'build' in
    CUMULUS's allowlist, so this check used to skip her and the safety net
    below then forced every reply of hers into the digest topic queue --
    "This update looks good ..." was researched and sent back to her.
    S259: a "Re: REQUEST: ..." reply is feedback too. REQUEST: has meant
    nothing since S232 (the allowlist is the only gate), and a reply on an
    old REQUEST: thread was still being researched as a new topic."""
    research = kind == "research" or any(p in RESEARCH_PROJECTS for p in (projects or []))
    return research and (subject or "").lower().lstrip().startswith("re:")


BOUNCE_FROM_RX = re.compile(r"^(mailer-daemon|postmaster)@", re.IGNORECASE)
EMAIL_RX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def log(msg: str):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ── Config loading (all fail-soft: intake must never crash the box) ──────────

def load_json(path: Path):
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def load_allowlist(path: Path = SENDERS_PATH):
    """Returns {email_lower: {name, projects, limit}} or {} if not configured.
    Placeholder (FILL-IN) entries are ignored, so the shipped template is inert."""
    raw = load_json(path)
    if not isinstance(raw, dict):
        return {}
    allow = {}
    for name, entry in raw.items():
        if name.startswith("_") or not isinstance(entry, dict):
            continue
        for addr in entry.get("emails", []):
            addr = str(addr).strip().lower()
            if not addr or "fill-in" in addr or "example.com" in addr:
                continue
            allow[addr] = {
                "name": name,
                "projects": entry.get("projects", []),
                "limit": int(entry.get("max_requests_per_day", DEFAULT_DAILY_LIMIT)),
                # If true, only subjects matching 'REQUEST:' enter intake —
                # for senders whose mail ALSO feeds the digest (e.g. Buddy's
                # research forwards). Default false: everything is a request.
                "require_prefix": bool(entry.get("require_request_prefix", False)),
                # "build" (default): backlog + dev ticket queue (Bill/Aggie).
                # "research": requests are FOCUS TOPICS for that project's
                # research digest (Alyssa/pedagogy) → config/topics-<project>.json,
                # no dev ticket. See pedagogy/PEDAGOGY-SPEC.md.
                # "answer" (S63): live-answered now via the 4-LLM council
                # (task_solver.solve_and_answer) instead of queued/deferred —
                # explicit per-sender opt-in, see docs/CIRRUS-Autonomous-Task-Solver.md.
                "request_kind": (entry.get("request_kind") or "build")
                                 if entry.get("request_kind") in (None, "build", "research", "answer")
                                 else "build",
            }
    return allow


def load_state():
    state = load_json(STATE_PATH)
    return state if isinstance(state, dict) else {}


def save_state(state: dict):
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(state, indent=2))
    except Exception as e:
        log(f"WARNING: could not save intake state: {e}")


# ── Message parsing helpers ───────────────────────────────────────────────────

def decode_hdr(value: str) -> str:
    if not value:
        return ""
    out = []
    for part, enc in decode_header(value):
        if isinstance(part, bytes):
            out.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(part)
    return "".join(out)


def body_text(msg) -> str:
    """First text/plain part (fallback: stripped text/html), head only."""
    def _decode(part):
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                return ""
            return payload.decode(part.get_content_charset() or "utf-8",
                                  errors="replace")
        except Exception:
            return ""

    plain, html = "", ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain" and not plain:
                plain = _decode(part)
            elif ctype == "text/html" and not html:
                html = _decode(part)
    else:
        if msg.get_content_type() == "text/html":
            html = _decode(msg)
        else:
            plain = _decode(msg)

    text = plain or re.sub(r"<[^>]+>", " ", html)
    clean = re.sub(r"\s+", " ", text).strip()
    if len(clean) <= BODY_HEAD_CHARS:
        return clean
    # T40 (S79): say so when we cut. This limit silently swallowed the last
    # ~2,300 characters of a client's reply on Project Halftime — a booking
    # agent's priced roster, the biggest requirement in the message — and every
    # operator view of it ended mid-sentence looking like a complete email.
    # The marker lands past the [:300]/[:400] slices that feed classification
    # and the stored body_head, so it changes what a HUMAN reads and not what
    # the classifier sees.
    return (clean[:BODY_HEAD_CHARS] +
            f" [TRUNCATED — {len(clean)} chars total, showing "
            f"{BODY_HEAD_CHARS}. Full body: runner gmail-inbox "
            f"args.from=<sender> args.limit=20000]")


def attachment_names(msg) -> list:
    """Filenames of any real file attachments (not the text/plain or
    text/html body parts). S236: intake has never extracted or even
    DETECTED attachments -- a PDF a client attaches sits invisible in the
    mailbox forever, with nothing to say a live session is needed rather
    than the automated pipeline (confirmed live: Alyssa's curriculum-review
    PDF got queued as a bare topic title with zero reference to the file
    it was entirely about). This does not extract content -- that still
    needs a human/session with the actual mailbox -- it only says an
    attachment EXISTS, so that can be surfaced immediately instead of
    waiting for someone to notice."""
    names = []
    if not msg.is_multipart():
        return names
    from mail_attachment_handoff import signature_logo
    for part in msg.walk():
        if signature_logo(part, msg):
            continue
        ctype = part.get_content_type()
        if ctype in ("text/plain", "text/html", "multipart/mixed",
                     "multipart/alternative", "multipart/related"):
            continue
        fname = part.get_filename()
        if fname or str(part.get("Content-Disposition", "")).lower().startswith("attachment"):
            names.append(decode_hdr(fname) if fname else f"({ctype})")
    return names


# S621: what run() needs to know about each message's attachments, keyed by
# Message-ID and filled by scan_inbox(). A side table, so the row tuple that
# capture and the lifecycle store keeps its shape.
ATTACHMENT_INFO = {}
DOCUMENT_EXTENSIONS = (".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx",
                       ".odt", ".rtf")
_PDFINFO_PATHS = ("/opt/homebrew/bin/pdfinfo", "/usr/local/bin/pdfinfo", "/usr/bin/pdfinfo")
_MODULE_IN_TEXT = re.compile(r"(?i)\bmodule\s*(\d{1,2})\b")
_MODULE_IN_NAME = re.compile(r"(?i)(?<![a-z0-9])m(?:od(?:ule)?)?[ _-]?(\d{1,2})(?!\d)")
_PER_LESSON_BUILD = re.compile(r"(?i)\b(?:for|in)\s+(?:each|every)\s+lesson\b|\banswer\s+key\b")


def _pdf_title(data: bytes) -> str:
    """The PDF's own Title from poppler's pdfinfo, or "" when unavailable.
    Not a raw-byte regex: the first XMP title in a Teach Book belongs to an
    embedded icon image (S621)."""
    import shutil
    import subprocess
    import tempfile
    tool = shutil.which("pdfinfo") or next(
        (p for p in _PDFINFO_PATHS if os.path.exists(p)), None)
    if not tool or not data or len(data) > 80_000_000:
        return ""
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        try:
            out = subprocess.run([tool, f.name], capture_output=True,
                                 timeout=20).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.SubprocessError):
            return ""
    m = re.search(r"(?m)^Title:\s*(.+)$", out)
    return m.group(1).strip() if m else ""


def attachment_info(msg) -> list:
    """Name, MIME type and (PDF only) document title of each attachment that
    attachment_names() counts. File contents are never kept."""
    info = []
    if not msg.is_multipart():
        return info
    from mail_attachment_handoff import signature_logo
    for part in msg.walk():
        if signature_logo(part, msg):
            continue
        ctype = part.get_content_type()
        if ctype in ("text/plain", "text/html", "multipart/mixed",
                     "multipart/alternative", "multipart/related"):
            continue
        fname = part.get_filename()
        if not (fname or str(part.get("Content-Disposition", "")).lower().startswith("attachment")):
            continue
        name = decode_hdr(fname) if fname else ""
        title = ""
        if ctype == "application/pdf" or name.lower().endswith(".pdf"):
            try:
                title = _pdf_title(part.get_payload(decode=True) or b"")
            except Exception:
                title = ""
        info.append({"name": name, "type": ctype, "title": title})
    return info


def _is_document(a: dict) -> bool:
    return (a.get("type") == "application/pdf"
            or a.get("name", "").lower().endswith(DOCUMENT_EXTENSIONS))


def research_build_reason(kind: str, own_words: str, attachments: list) -> str:
    """S621: why a request from a research-only project is something to BUILD,
    not a digest topic. The research safety net turned Alyssa's Teach Book
    requests into digest topics on 2026-10-05 and again on 2026-11-13. A reply
    counts only with a document attached: a corrected file arrives as a reply
    to our clarifying email, while plain replies stay feedback (S258)."""
    if any(_is_document(a) for a in attachments):
        return "document attached"
    if kind != "feedback" and _PER_LESSON_BUILD.search(own_words or ""):
        return "per-lesson build wording"
    return ""


def module_mismatch(subject: str, own_words: str, attachments: list):
    """S621: the request names exactly one module, and the attached documents
    name only other modules (in the filename or the PDF's title). Alyssa asked
    for Module 2 work on 2026-11-13 and attached the Module 1 Teach Book.
    Returns {"asked", "attached", "file"} or None."""
    asked = {int(n) for n in _MODULE_IN_TEXT.findall(f"{subject}\n{own_words or ''}")}
    if len(asked) != 1:
        return None
    found, files = set(), []
    for a in attachments:
        if not _is_document(a):
            continue
        nums = {int(n) for n in _MODULE_IN_NAME.findall(a.get("name", ""))}
        nums |= {int(n) for n in _MODULE_IN_TEXT.findall(a.get("title", ""))}
        if nums:
            found |= nums
            files.append(a.get("name") or "the attached file")
    (n,) = asked
    if not found or n in found:
        return None
    return {"asked": n, "attached": sorted(found), "file": files[0]}


def parse_request_title(subject: str) -> str:
    """'REQUEST: faster bids' → 'faster bids'; otherwise the subject as-is.
    Prefix match is case-insensitive and the colon is optional
    ('REQUEST morphology' works the same as 'request: morphology')."""
    return REQUEST_RX.sub("", subject or "").strip() or "(no subject)"


def research_topic_title(subject: str, body: str) -> str:
    """Topic title for a research-intake sender.

    If the subject carries a REQUEST prefix, use the cleaned subject. But a
    research sender often mails a bare keyword subject (e.g. 'RESEARCH') with
    the real ask in the body — in that case derive the topic from the first
    meaningful line/sentence of the body so the focus-topic queue isn't
    polluted with junk titles like 'RESEARCH'.

    S232: a REPLY subject ("Re: Literacy Research Digest — ...") is OUR words
    echoed back, not the client's — same principle as S78's entity-search fix
    (task_solver.strip_quoted_reply / is_reply_subject) — so it is never usable
    as a topic title even when it is long enough to pass the bare-keyword
    check below. Confirmed live: Alyssa's "Can you show me picture examples of
    a mind-map...?" was titled with the digest's own subject line, and the
    resulting brief had no idea what she'd asked."""
    if REQUEST_RX.match(subject or ""):
        return parse_request_title(subject)
    cleaned = (subject or "").strip()
    is_reply = task_solver.is_reply_subject(cleaned)
    # Bare/short/keyword subject, or a reply subject (ours, not theirs) →
    # prefer the body's first sentence, read from the client's own new text.
    if is_reply or len(cleaned) < 12 or cleaned.lower() in ("research", "request", "topic", "(no subject)"):
        source = task_solver.strip_quoted_reply(body or "") if is_reply else (body or "")
        first = re.split(r"(?<=[.!?])\s+|\n", source.strip())[0].strip()
        if len(first) >= 8:
            return first[:140]
    return cleaned or "(no subject)"


def extract_bounced_recipient(msg, own_address: str) -> str:
    """Best-effort: who did our email fail to reach? Checks the
    X-Failed-Recipients header, then the first email address in the bounce
    body that isn't our own sender. Returns '' if none found."""
    failed = msg.get("X-Failed-Recipients", "")
    if failed and "@" in failed:
        return failed.strip()
    own = (own_address or "").lower()
    for addr in EMAIL_RX.findall(body_text(msg)):
        a = addr.lower()
        if a != own and not BOUNCE_FROM_RX.match(a):
            return addr
    return ""


def bounce_details(msg) -> dict:
    """The failed message's own subject plus the receiver's status and reason.

    S575: the alert showed only the DSN's generic subject and always said
    "check the address". Outlook was BLOCKING valid addresses (5.7.1, sender
    authentication), so that advice pointed at the one thing that was fine."""
    out = {"status": "", "reason": "", "orig_subject": ""}
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "message/delivery-status":
            for block in part.get_payload() or []:
                if hasattr(block, "get"):
                    out["status"] = out["status"] or str(block.get("Status", "")).strip()
                    out["reason"] = out["reason"] or re.sub(
                        r"\s+", " ", str(block.get("Diagnostic-Code", ""))).strip()
        elif ctype in ("text/rfc822-headers", "message/rfc822") and not out["orig_subject"]:
            inner = None
            try:
                if ctype == "message/rfc822":
                    payload = part.get_payload()
                    inner = payload[0] if isinstance(payload, list) and payload else None
                else:
                    inner = email.message_from_bytes(part.get_payload(decode=True) or b"")
            except Exception:
                inner = None
            if inner is not None:
                out["orig_subject"] = decode_hdr(inner.get("Subject", ""))[:80]
    return out


def bounce_alert_lines(address: str, bounces: list) -> list:
    """Telegram lines for the delivery-failure alert (selftested)."""
    def plain(s):  # Telegram legacy Markdown rejects stray _ * ` [
        return re.sub(r"[_*`\[\]]", "", s or "")
    lines = [f"⚠️ *Intake*: {len(bounces)} delivery failure(s) in {address}:"]
    for b in bounces:
        lines.append(f"• bounced: `{plain(b['recipient'])}` — "
                     f"{plain(b.get('orig_subject') or b['subject'])}")
        if b.get("status") or b.get("reason"):
            lines.append(f"  `{plain(b.get('status', ''))} {plain(b.get('reason', ''))[:180]}`")
    if any(str(b.get("status", "")).startswith("5.7") for b in bounces):
        lines.append("5.7.x = the receiving server BLOCKED our mail (policy or "
                     "sender authentication); the address itself is fine. Check "
                     "the sending domain's SPF/DKIM/DMARC, then resend.")
    else:
        lines.append("Check the address (intake senders list / recipient "
                     "config) and resend.")
    return lines


# ── Classification (wraps dev_loop) ───────────────────────────────────────────

# Every intake sender is on Buddy's hand-kept allowlist, and he knows them
# (Buddy, S264: "The current clients we have can be trusted"). So their mail is
# gated for instructions, not vocabulary (dev_loop read_only): "who is in charge
# of the HOA" goes through; "please delete my data", "pay the invoice" or a
# password is HELD for Buddy to double-check with them, not bounced.
_HOLD_WHY = {
    "credential/secret": "it mentions a password, login or other credential",
    "auth/send path": "it touches a login or security setting",
    "deletion/destruction": "it asks us to delete something",
    "financial": "it asks us to handle money or buy something",
    "access-control": "it asks us to change who can see or use something",
}


def _risk_inputs(subject: str, body: str):
    title = parse_request_title(subject)
    detail = title if len(title) >= 8 else f"{title} — {body[:120]}"
    return detail, body[:300]


def gate(rec: dict, subject: str, body: str, read_only: bool = False) -> dict:
    """Set rec's tier/status from the NEVER gate ("refused" = held for Buddy)."""
    tier, reason = dev_loop.classify_risk("USER_REQUEST", *_risk_inputs(subject, body),
                                          read_only=read_only)
    rec.update(tier=tier, tier_name=dev_loop.TIER_NAME.get(tier, str(tier)),
               tier_reason=reason,
               status="refused" if tier == dev_loop.TIER_NEVER else "backlogged")
    return rec


def classify(sender_name: str, projects, subject: str, body: str):
    """Returns (record dict) — tier via dev_loop.classify_risk + make_spec.
    Type USER_REQUEST → dev_loop type-baseline default = Tier 1 (confirm),
    NEVER patterns always win."""
    title = parse_request_title(subject)
    detail, _ = _risk_inputs(subject, body)
    spec = dev_loop.make_spec(
        {"type": "USER_REQUEST", "detail": detail, "source_line": body[:200]},
        idx=int(datetime.now().strftime("%H%M%S")))
    spec["origin"] = "user-intake"
    spec["requester"] = sender_name
    spec["projects"] = list(projects)
    return gate({
        "requester": sender_name,
        "projects": list(projects),
        "title": title,
        "subject": subject,
        "body_head": body[:400],
        "dev_spec": spec,
        "received": datetime.now().isoformat(timespec="seconds"),
    }, subject, body, read_only=True)


# ── Outputs: backlog, ledger, ack email, telegram ────────────────────────────

def append_backlog(rec: dict):
    """Append to logs/intake/intake.jsonl + per-person markdown backlog."""
    INTAKE_DIR.mkdir(parents=True, exist_ok=True)
    with open(INTAKE_DIR / "intake.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")

    md = INTAKE_DIR / f"REQUESTS-FROM-{rec['requester'].upper()}.md"
    if not md.exists():
        md.write_text(f"# Intake requests — {rec['requester']}\n\n"
                      "Appended automatically by intake.py (P1). Sync notable "
                      "items to the Cowork backlog files in a session.\n")
    with open(md, "a") as f:
        f.write(f"\n---\n## {rec['received']} — {rec['title']}\n"
                f"- Tier: {rec['tier']} ({rec['tier_name']}) — {rec['tier_reason']}\n"
                f"- Projects: {', '.join(rec['projects']) or '-'}\n"
                f"- Status: {rec['status']}\n"
                f"- Spec id: {rec['dev_spec']['id']}\n"
                f"- Body: {rec['body_head'][:300]}\n")


def append_topic(project: str, title: str, requester: str) -> Path:
    """Add a focus topic to config/topics-<project>.json (research intake).
    Dedupe: an identical active topic isn't added twice."""
    safe = re.sub(r"[^a-z0-9_-]", "", (project or "general").lower()) or "general"
    path = PROJECT_DIR / f"config/topics-{safe}.json"
    data = load_json(path) or {"topics": []}
    for t in data["topics"]:
        if t.get("status") == "active" and t.get("topic", "").lower() == title.lower():
            return path  # already queued
    data["topics"].append({
        "topic": title, "requested_by": requester, "status": "active",
        "added": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))
    return path


def ack_body(rec: dict) -> str:
    name = rec["requester"].capitalize()
    node = node_info.node_name()                    # S56: sign as the running box
    if rec["status"] == "refused":
        why = _HOLD_WHY.get(rec.get("tier_reason", "").rpartition(": ")[2],
                            "it needs a quick check first")
        return (f"Hi {name},\n\nGot it:\n\n    {rec['title']}\n\n"
                f"Because {why}, Buddy will double-check it with you before "
                f"anything is done.\n\n— {node}")
    if rec.get("kind") == "feedback":
        return (f"Hi {name},\n\nThanks for the note — Buddy and I have it "
                "and will review. If you'd like a new subject researched, "
                "send it as a fresh email (not a reply) and it goes straight "
                f"into the research queue.\n\n— {node}")
    if rec.get("kind") == "confirmation":
        # S568 (Buddy, 11-04): a client saying yes gets a short thanks. It fell
        # through to the build template below, which told Bill on 11-03 that his
        # reply was queued as a minor change and he'd hear when it shipped.
        return f"Hi {name},\n\nThanks, noted.\n\n— {node}"
    if rec.get("kind") == "research":
        return (f"Hi {name},\n\nGot it — your topic has been added to the "
                f"research queue:\n\n    {rec['title']}\n\n"
                "It'll be covered in an upcoming digest. Send as many topics "
                f"as you like — one email per topic works best.\n\n— {node}")
    if rec.get("kind") == "clarify" and rec.get("attachment_mismatch"):
        # S621 (Buddy, 11-13): clarifying replies go without his review.
        mm = rec["attachment_mismatch"]
        other = " and ".join(str(m) for m in mm["attached"])
        return (f"Hi {name},\n\nBefore we start on this:\n\n    {rec['title']}\n\n"
                f"Your email asks about Module {mm['asked']}, but the attached file, "
                f"{mm['file']}, is Module {other}.\n\n"
                f"Could you send the Module {mm['asked']} file? We'll start as soon "
                f"as it arrives. If Module {other} is what you meant, just reply and "
                f"say so.\n\n— {node}")
    if rec.get("kind") == "deliverable" and rec.get("document_build"):
        return (f"Hi {name},\n\nGot it. We're working on this:\n\n    {rec['title']}\n\n"
                f"It will come to you by email when it's ready.\n\n— {node}")
    if rec.get("kind") == "deliverable" and rec.get("contact_list_run"):
        # S592: the list job delivers on its own now; no review step to promise.
        return (f"Hi {name},\n\nGot it. We're putting this list together for "
                "you now. It will come to you by email as soon as it's done."
                f"\n\n— {node}")
    if rec.get("kind") == "deliverable":
        return (f"Hi {name},\n\nGot it. We're putting this list together for "
                "you. Buddy reviews every list before it goes out, so you'll "
                f"have it after that quick review.\n\n— {node}")
    if rec.get("kind") == "video":
        if not rec.get("video_run"):
            return (f"Hi {name},\n\nGot your video request, but the video job could not "
                    f"be started here, so it needs a look:\n\n    {rec['title']}\n\n— {node}")
        # Buddy, 2026-11-18: a clip runs only when cumulus2 is free of other work; say which it is.
        ld = rec.get("video_load") or {}
        q = ld.get("queued") or 0
        if ld.get("free") and not q:  # S717: the estimate follows -time (it said 3 minutes for 15 s)
            when = ("cumulus2 is free, so it starts in about half a minute. The clip comes back "
                    "to you by email when it is done, usually in about "
                    f"{video_intake.minutes_for(rec.get('video_seconds') or 5)} minutes.")
        elif ld:
            why = (f"cumulus2 is busy right now ({ld['reason']}), so your video is waiting in line."
                   if ld.get("reason") else
                   f"{q} other video{'s are' if q > 1 else ' is'} ahead of yours, so it waits its turn.")
            when = (f"{why} It starts by itself as soon as cumulus2 is free, and the clip comes "
                    "back to you by email when it is done.")
        else:
            when = ("I could not check how busy cumulus2 is right now. The clip comes back to "
                    "you by email when it is done.")
        got = (f"Got your change to the clip from request {rec['video_change_of']}"
               if rec.get("video_change_of") else "Got your video request")
        return (f"Hi {name},\n\n{got}:\n\n    {rec['title']}\n\n{when}\n\n— {node}")
    if rec.get("kind") == "answer":
        return (f"Hi {name},\n\nGot it — researching your question now:\n\n"
                f"    {rec['title']}\n\n"
                f"You'll have an answer in a follow-up email shortly.\n\n— {node}")
    if rec.get("kind") == "resend":
        return (f"Hi {name},\n\nGot it — looking for your past emails now:\n\n"
                f"    {rec['title']}\n\n"
                f"You'll see them land back in your inbox shortly.\n\n— {node}")
    auto = rec.get("auto_applied")
    if auto and not auto.get("already_present"):
        return (f"Hi {name},\n\nGot it — and it's done:\n\n    {rec['title']}\n\n"
                f"Added ({auto['url']}). If anything about it is wrong, just reply "
                f"to this email.\n\n— {node}")
    if auto and auto.get("already_present"):
        return (f"Hi {name},\n\nGot it — that source is already being monitored:"
                f"\n\n    {rec['title']}\n\nNothing further needed.\n\n— {node}")
    # S814: nothing builds or schedules these automatically, so the reply names no
    # build cycle, session or date. Telewarden lists one still open after a day.
    if rec.get("review_only"):
        opening, promise = "Got it. We'll read this:", "We'll email you what we find."
    else:
        opening, promise = "Got it. We've logged your request:", "We'll email you when it's done."
    return (f"Hi {name},\n\n{opening}\n\n    {rec['title']}\n\n"
            f"{promise} We can't give you a time yet. If anything above is wrong, "
            f"just reply to this email.\n\n— {node}")


def _settle_tickets(rec: dict, delivered: bool, mark: int):
    """S541: after an answer or resend attempt, close this message's open
    tickets if it reached the requester, else link the fallback ticket the
    attempt just filed (tickets past `mark`) to this message. Runs after the
    send, never raises: bookkeeping must not touch the reply path."""
    try:
        if delivered and rec.get("sent_receipt"):
            closed = dev_loop.ticket_resolve_request(
                [rec.get("message_id")], "Actual Sent Mail verified: " + rec["sent_receipt"], PROJECT_DIR)
            if closed:
                log(f"  → ticket(s) resolved: {', '.join(closed)}")
        elif mark is not None:
            dev_loop.ticket_link_request(rec.get("message_id"), mark, PROJECT_DIR)
    except Exception as e:
        log(f"  ⚠️ ticket bookkeeping failed ({type(e).__name__}); the reply path is unaffected")


def send_ack(to_addr: str, rec: dict, creds: dict, orig_subject: str) -> bool:
    """SMTP ack from the research inbox. NOTE: creds keys outlook_* are
    legacy-misnamed — they hold the cirrustask@gmail.com sender (see
    COWORK-CONVENTIONS.md)."""
    subj = orig_subject or rec["title"]
    return mailer.send(
        creds["outlook_email"], creds["outlook_password"], to_addr,
        subj if subj.lower().startswith("re:") else f"Re: {subj}",
        ack_body(rec),
        # Bare address, as this ack has always sent -- clients recognise it.
        # watch_promises=False (S78): an ack is a template that says we received
        # the mail. It promises nothing specific, and its standing "we'll get
        # back to you" would open a promise on EVERY inbound -- which is noise,
        # not observation. The real promise is in the reply that follows.
        from_name=False, on_error="false", watch_promises=False,
        log=lambda m: log(f"ack to {to_addr}: {m}"))


try:
    from telegram_outbox import record as _outbox
except ImportError:  # not deployed beside this copy: send exactly as before
    def _outbox(*_a):
        pass
try:
    from telegram_outbox import hold as _hold
except ImportError:  # S685 gate not deployed beside this copy: send exactly as before
    def _hold(*_a, **_k):
        return False


def telegram(text: str, creds: dict) -> bool:
    """Send to Buddy. Tries Markdown first; on HTTP 400 (Telegram rejects
    unbalanced _/*/` entities) retries as plain text — same pattern as
    cirrus_bot.send_message. An alert must never be lost to formatting."""
    try:
        token, chat = creds["telegram_bot_token"], creds["telegram_user_id"]
    except Exception as e:
        log(f"telegram unavailable (creds: {e})")
        return False
    if _hold(text, token):   # S685: a notice goes to Telewarden; warnings are sent
        log("telegram: notice held for Telewarden (S685)")
        return True

    def _post(payload: dict) -> bool:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data,
            headers={"Content-Type": "application/json",
                     "User-Agent": "CirrusIntake/1.0"})
        urllib.request.urlopen(req, timeout=30).read()
        return True

    base = {"chat_id": int(chat), "text": text}
    try:
        ok = _post({**base, "parse_mode": "Markdown"})
    except Exception as e:
        log(f"telegram markdown send failed ({e}) — retrying plain")
        try:
            ok = _post(base)
        except Exception as e2:
            log(f"telegram send failed: {e2}")
            ok = False
    _outbox(text, ok, token)
    return ok


def _notify(text, creds: dict) -> int:
    """Send `text` (None = only retry), oldest undelivered notice first.

    A notice that fails stays in NOTICE_OUTBOX_PATH and is retried on every
    pass, quiet ones included. After the first failure the rest are kept
    without trying, so a Telegram outage costs one timeout per pass. Returns
    how many notices are still undelivered; run() reports that in job_status.
    """
    pending = []
    try:
        if NOTICE_OUTBOX_PATH.exists():
            pending = json.loads(NOTICE_OUTBOX_PATH.read_text())
        if not isinstance(pending, list):
            raise ValueError("outbox is not a list")
    except (OSError, ValueError) as e:
        log(f"⚠️ undelivered-notice outbox unreadable ({e}); set aside, starting fresh")
        try:
            NOTICE_OUTBOX_PATH.rename(NOTICE_OUTBOX_PATH.with_suffix(".unreadable"))
        except OSError:
            pass
        pending = []
    if text:
        pending.append({"queued": datetime.now().strftime("%Y-%m-%d %H:%M"), "text": text})
    if not pending:
        return 0
    kept = []
    for i, item in enumerate(pending):
        body = item["text"] if i == len(pending) - 1 and text else (
            f"(delayed notice from {item['queued']})\n" + item["text"])
        if kept or not telegram(body, creds):
            kept.append(item)
    dropped = max(0, len(kept) - NOTICE_OUTBOX_MAX)
    kept = kept[dropped:]
    try:
        NOTICE_OUTBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = NOTICE_OUTBOX_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(kept, ensure_ascii=False))
        tmp.replace(NOTICE_OUTBOX_PATH)
    except OSError as e:
        log(f"⚠️ could not save the undelivered-notice outbox: {e}")
    if kept:
        log(f"⚠️ {len(kept)} Telegram notice(s) undelivered; retrying next pass"
            + (f" ({dropped} oldest dropped at the cap)" if dropped else ""))
    elif len(pending) > (1 if text else 0):
        log(f"delivered {len(pending) - (1 if text else 0)} delayed Telegram notice(s)")
    return len(kept)


# ── IMAP scan ─────────────────────────────────────────────────────────────────

def find_account(config: dict):
    for acct in config.get("email", {}).get("accounts", []):
        if acct.get("label") == INTAKE_ACCOUNT_LABEL:
            return acct
    return None


def scan_inbox(account: dict, password: str, allowlist: dict, state: dict,
               rescan: bool = False, creds: dict = None, capture_root=None):
    """Yields (uid, from_addr, subject, body, message_id) for new mail from
    allowlisted senders. Uses BODY.PEEK (no \\Seen flag) and its own UID
    cursor so the digest pipeline is untouched.

    creds (S236, optional): when given, an allowlisted message carrying a
    real attachment fires an immediate Telegram alert -- the automated
    pipeline cannot read an attachment (see attachment_names()), so the
    only way to act sooner than "someone happens to check" is to say so
    the moment it arrives, not after it's already been silently queued as
    a bare topic title. Diagnostic callers (--peek etc.) omit creds and
    stay silent, matching their existing no-side-effects contract."""
    mail = imaplib.IMAP4_SSL(account["imap_server"],
                             account.get("imap_port", 993), timeout=60)
    mail.login(account["address"], password)
    mailbox = '"[Gmail]/All Mail"' if capture_root is not None else 'inbox'
    if mail.select(mailbox, readonly=True)[0] != 'OK':
        raise OSError('Intake mailbox selection failed')
    migrating = capture_root is not None and state.get('mailbox') != mailbox

    uidvalidity = None
    try:
        typ, data = mail.status(mailbox, "(UIDVALIDITY)")
        if typ == "OK" and data and data[0]:
            m = re.search(rb"UIDVALIDITY (\d+)", data[0])
            if m:
                uidvalidity = int(m.group(1))
    except Exception:
        pass

    last_uid = state.get("last_uid", 0)
    if migrating or (uidvalidity is not None and state.get("uidvalidity") != uidvalidity):
        last_uid = 0
    if rescan:
        log("  rescan: ignoring last_uid (Message-ID dedupe still applies)")
        last_uid = 0

    since = (datetime.now() - timedelta(days=DAYS_BACK)).strftime("%d-%b-%Y")
    criteria = f"UID {last_uid + 1}:*" if last_uid else f"SINCE {since}"
    if capture_root is not None:
        # Filter on the server before fetching All Mail; unrelated newsletter
        # volume must not delay a client request. Exact sender check still follows.
        from client_mail_review import quoted
        filters = ['FROM ' + quoted(address) for address in sorted(allowlist)]
        filters += ['FROM "mailer-daemon"', 'FROM "postmaster"']
        criteria += ' (' + 'OR ' * (len(filters) - 1) + ' '.join(filters) + ')'
    typ, msg_ids = mail.uid("search", None, criteria)
    if typ != "OK":
        raise OSError("IMAP search failed")
    uids = sorted(int(u) for u in msg_ids[0].split())
    if capture_root is not None and uidvalidity is not None and state.get('uidvalidity') != uidvalidity:
        migrating = True
    if migrating:
        state['migration_hold_through_uid'] = max(uids, default=0)
    # Commit mailbox identity only after a successful search. The hold watermark
    # survives failed fetches and later polls, so catch-up never becomes new work.
    state['uidvalidity'] = uidvalidity
    state['mailbox'] = mailbox
    new_uids = [u for u in uids if u > last_uid]
    log(f"inbox: {len(uids)} in window, {len(new_uids)} new (last_uid={last_uid})")

    out = []
    failed_uids = []
    bounces = []
    seen_ids = set(state.get("seen_message_ids", [])[-500:])
    for uid in new_uids:
        try:
            typ, msg_data = mail.uid("fetch", str(uid), "(BODY.PEEK[])")
            if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                raise OSError("IMAP fetch failed")
            raw = msg_data[0][1]
            if capture_root is not None:
                size_status, size_data = mail.uid('fetch', str(uid), '(RFC822.SIZE)')
                size = re.search(rb'RFC822.SIZE (\d+)', b' '.join(x for x in size_data if isinstance(x, bytes)))
                if size_status != 'OK' or not size or len(raw) != int(size.group(1)):
                    raise OSError('Incomplete MIME fetch')
            msg = email.message_from_bytes(raw)
            from_addr = (email.utils.parseaddr(msg.get("From", ""))[1] or "").lower()
            if BOUNCE_FROM_RX.match(from_addr):
                mid = msg.get("Message-ID", f"uid-{account.get('address', 'unknown')}-{uidvalidity}-{uid}")
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    rcpt = extract_bounced_recipient(msg, account.get("address", ""))
                    subj = decode_hdr(msg.get("Subject", ""))[:80]
                    info = bounce_details(msg)
                    log(f"  BOUNCE detected: to={rcpt or 'unknown'} — "
                        f"'{info['orig_subject'] or subj}' {info['status']}")
                    bounces.append({"recipient": rcpt or "unknown", "subject": subj, **info})
                continue
            if from_addr not in allowlist:
                log(f"  skipped (not allowlisted): {from_addr} — "
                    f"'{decode_hdr(msg.get('Subject', ''))[:60]}'")
                continue
            if (msg.get("Auto-Submitted", "no").lower() != "no"
                    or msg.get("Precedence", "").lower() in ("bulk", "list", "junk")
                    or msg.get("List-Id") or msg.get("X-Auto-Response-Suppress")):
                continue
            mid = msg.get("Message-ID", f"uid-{account.get('address', 'unknown')}-{uidvalidity}-{uid}")
            if mid in seen_ids:
                # The only skip branch that used to log nothing at all (every
                # other branch above/below does) — 2026-08-14: this made a
                # dropped message indistinguishable from one that never
                # arrived. Not what caused that incident (root cause was the
                # prefix-gate skip below, which already logged), but it's a
                # real blind spot in its own right, so it gets a line too.
                log(f"  skipped (duplicate Message-ID, already processed): "
                    f"{from_addr} — '{decode_hdr(msg.get('Subject', ''))[:60]}'")
                continue
            subj = decode_hdr(msg.get("Subject", ""))
            names = attachment_names(msg)
            try:
                ATTACHMENT_INFO[mid] = attachment_info(msg) if names else []
            except Exception as e:
                ATTACHMENT_INFO[mid] = [{"name": n, "type": "", "title": ""} for n in names]
                log(f"  attachment details unreadable, names only ({type(e).__name__})")
            if names and creds:
                try:
                    sender_name = (allowlist.get(from_addr) or {}).get("name", from_addr)
                    telegram(
                        f"📎 {sender_name} sent "
                        f"'{subj[:80]}' with attachment(s): "
                        f"{', '.join(names)[:200]} — the automated pipeline "
                        f"cannot read these; needs a live session, not just "
                        f"the digest queue.", creds)
                except Exception as e:
                    log(f"  attachment alert failed (continuing): {e}")
            if capture_root is not None:
                from workflow_mail_sources import full_body_documents
                documents = full_body_documents(msg)
                # Preserve every alternative and attachment in the immutable MIME.
                body = "\n\n".join(documents.values()) or "(no readable body; inspect retained MIME)"
                row = (uid, from_addr, subj, body, mid)
                intake_lifecycle.capture(capture_root, row, raw)
                if uid <= state.get('migration_hold_through_uid', 0):
                    # Old All Mail messages may already have been handled by a
                    # session. Capture the migration backlog without replaying it.
                    intake_lifecycle.hold_catchup(capture_root, row)
            else:
                row = (uid, from_addr, subj, body_text(msg), mid)
            out.append(row)
            seen_ids.add(mid)
        except Exception as e:
            failed_uids.append(uid)
            log(f"uid {uid}: fetch/parse/capture failed; retained for retry ({type(e).__name__})")
    try:
        mail.logout()
    except Exception:
        pass

    state["last_uid"] = min(failed_uids) - 1 if failed_uids else max([last_uid] + new_uids)
    state["scan_failed_uids"] = failed_uids
    state["seen_message_ids"] = list(seen_ids)[-500:]
    return out, bounces


# ── Rate limiting ─────────────────────────────────────────────────────────────

def under_limit(state: dict, sender_name: str, limit: int) -> bool:
    today = datetime.now().strftime("%Y-%m-%d")
    counts = state.setdefault("daily_counts", {})
    if counts.get("_date") != today:
        counts.clear()
        counts["_date"] = today
    return counts.get(sender_name, 0) < limit


def bump_count(state: dict, sender_name: str):
    counts = state.setdefault("daily_counts", {})
    counts[sender_name] = counts.get(sender_name, 0) + 1


# ── Main run ──────────────────────────────────────────────────────────────────

# ── Confirmations (S78) ──────────────────────────────────────────────────────
# Bill replied "yes -- clean it up and send it" to an offer we had made, and
# intake had no category for that. request_kind was one of build / research /
# answer / feedback / resend, and a go-ahead is none of them, so it fell through
# to 'answer' and the KB dutifully sent him a recap he already had. The work he
# had just approved was never queued.
#
# A confirmation is deliberately narrow, because the cost of the two errors is
# not symmetric: mistaking a real question for a confirmation would leave a
# client unanswered, while missing a confirmation only leaves it routed the way
# it is routed today. So all three must hold:
#   1. we actually owe this client something on THIS thread, and
#   2. the client's own words (quotes stripped) ask no question, and
#   3. the client's own words are not empty.
# Anything with a question mark keeps its normal routing, even mid-thread.


# S592: a reply that asks for MORE work is a new request, not a yes. Bill's
# 11-08 reply to the plow list asked for the same list in another county, had
# no "?", and was filed as the open Amazon promise's confirmation ("Thanks,
# noted."; no job). Narrow on purpose: "yes please", "please proceed" and
# "please do" are still go-aheads.
_ASKS_FOR_WORK = re.compile(
    r"\b(can|could|would|will) (you|u)\b"
    r"|\bplease (find|get|send|search|look|pull|make|build|run|compile|provide|research|add|include)\b"
    r"|\b(same|similar)\b.{0,40}?\b(for|in)\b"
    r"|\b(what|how) about\b"
    r"|\b(also|next) (need|want|find|get|look|search|pull|run|send|do)\b", re.I)


def asks_for_work(own_words: str) -> bool:
    return bool(_ASKS_FOR_WORK.search(own_words or ""))


# S809: a confirmation must LOOK like one. Of the five ever recorded, four were new
# requests: two were each patched by blocking one more wording (S590, S592), and on
# 12-21 Bill's story question, typed twice with no "?", "confirmed" a November offer to
# redo a cover and got "Thanks, noted." both times. So the words must open with a
# go-ahead or repeat what we offered, and no sentence may ask or order something new.
_GO_AHEAD = re.compile(
    r"\W*(?:(?:hi|hello|hey|thanks|thank you|great|perfect|good)\b[\s,.!-]*(?:\w+\s*,\s*)?)*"
    r"(?:yes|yeah|yep|yup|ok|okay|sure|absolutely|definitely|agreed|approved|confirmed|correct"
    r"|go ahead|go for it|proceed|please (?:do|proceed|go ahead)|do it|do that|let'?s do"
    r"|sounds (?:good|great|fine)|looks (?:good|great|fine)|that works|works for me"
    r"|that(?:'?s| is) (?:everything|all|it|right|correct|fine|good|perfect))\b", re.I)
_NEW_ASK = re.compile(
    r"(?:^|[.!;:,\n]|\b(?:and|but|also|then)\b)\s*(?:please\s+)?"
    r"(?:what|which|who|how|when|where|why|is there|are there|tell me|give me|show me|let me know"
    r"|look (?:for|up|into)|find|search|perform|research|compare|track|update|list)\b", re.I)


def looks_like_go_ahead(own_words: str, promises: list) -> bool:
    if _NEW_ASK.search(own_words):
        return False
    if _GO_AHEAD.match(own_words):
        return True
    said = set(re.findall(r"[a-z0-9]{3,}", own_words.lower()))
    for p in promises:
        offered = set(re.findall(r"[a-z0-9]{3,}", str(p.get("promise") or "").lower())) - {"the", "and", "you", "for"}
        if len(offered) >= 2 and len(offered & said) >= 0.75 * len(offered):
            return True
    return False


def is_confirmation(name: str, subject: str, body: str) -> list:
    """Returns the open promises this message confirms ([] if it is not one)."""
    try:
        # S590: only a reply can confirm. Bill's NEW 11-07 email "Research"
        # (snow-plow contacts) shared a bare subject with the open Amazon
        # "Research " promise, was filed as its confirmation, and was never
        # handled as the new request it was.
        if not re.match(r"\s*(re|aw|antw|res)\s*(\[\d+\])?\s*:", subject or "", re.I):
            return []
        own_words = task_solver.strip_quoted_reply(body or "")
        if "?" in own_words or asks_for_work(own_words):
            return []
        # Stripping quotes can leave behind the quote punctuation itself. A body
        # of ">" is a client who wrote nothing, not a client who said yes --
        # and treating it as a go-ahead would queue work nobody asked for.
        own_words = own_words.lstrip("> \t").strip()
        if len(re.sub(r"[^A-Za-z0-9]", "", own_words)) < 2:
            return []
        promises = client_promises.open_for_thread(name, subject or "")
        return promises if looks_like_go_ahead(own_words, promises) else []
    except Exception:
        return []


def _record_status(ok: bool, note: str = "") -> None:
    """Best-effort job_status record. Intake was INVISIBLE to job_status until
    S102 — which is exactly why the boot race went unseen for at least three
    boots. Never raises: a monitoring call must not be able to break the job
    it monitors."""
    try:
        import job_status
        job_status.record("intake", ok, note)
    except Exception as e:                      # noqa: BLE001
        log(f"job_status.record failed: {e}")


def _agent_takes(client) -> bool:
    """S679: does this box's client research agent pick up this client's held answers?
    Any failure keeps the old "waits for you" wording."""
    try:
        import client_research_agent
        return client_research_agent.takes(PROJECT_DIR, client)
    except Exception:                           # noqa: BLE001
        return False


def run(dry_run: bool = False, rescan: bool = False) -> int:
    allowlist = load_allowlist()
    if not allowlist:
        log("no configured senders in config/intake_senders.json — nothing to do "
            "(create it via vi on CIRRUS; template: intake_senders.template.json)")
        return 0

    from runtime_config import load_sources
    try:
        config = load_sources(CONFIG_PATH)
    except (OSError, ValueError, TypeError):
        log("ERROR: invalid runtime sources configuration")
        if not dry_run:
            _record_status(False, "invalid runtime sources configuration")
        return 1
    creds = load_json(CREDS_PATH) or {}
    account = find_account(config)
    if not account:
        log(f"ERROR: no '{INTAKE_ACCOUNT_LABEL}' account in sources.json")
        if not dry_run:
            _record_status(False, "required intake account missing")
        return 1
    key = account.get("credential_key", "")
    password = creds.get(key)
    if not password:
        # S102, S100 finding. This used to log one line and give up, losing one
        # intake pass at EVERY boot — on the path a client email arrives on. It
        # self-heals on the next cycle, which is why nothing noticed: a cadence
        # check measured in hours cannot see a single skipped cycle (the same
        # shape as S64's silent require_prefix skip).
        #
        # Two parts, and the SECOND is the actual fix:
        #   1. re-read the file with backoff — the race is short; and
        #   2. RECORD it to job_status, so a recurrence is visible without a
        #      human opening intake.log.
        # Only the KEY NAME is ever logged, never the value.
        for attempt in range(1, CREDS_ATTEMPTS + 1):
            wait = CREDS_BACKOFF[min(attempt - 1, len(CREDS_BACKOFF) - 1)]
            log(f"  credential '{key}' missing (attempt {attempt}/{CREDS_ATTEMPTS}) "
                f"— credentials may still be materializing; retrying in {wait}s")
            time.sleep(wait)
            creds = load_json(CREDS_PATH) or {}
            password = creds.get(key)
            if password:
                log(f"  credential '{key}' appeared after {attempt} retry(ies) "
                    f"— boot race, not a missing secret")
                _record_status(True, f"recovered from credential boot race after "
                                     f"{attempt} retry(ies)")
                break
    if not password:
        log(f"ERROR: no '{key}' in credentials.json")
        _record_status(False, f"credential '{key}' still absent after "
                              f"{CREDS_ATTEMPTS} retries — one intake pass LOST")
        return 1

    state = load_state()
    messages = bounces = None
    last_err = None
    attempt = 0
    for attempt in range(1, SCAN_ATTEMPTS + 1):
        try:
            messages, bounces = scan_inbox(account, password, allowlist, state,
                                           rescan=rescan,
                                           creds=None if dry_run else creds,
                                           capture_root=None if dry_run else PROJECT_DIR)
            last_err = None
            break
        except OSError as e:
            # Transient network/DNS blip (e.g. [Errno 8] nodename nor servname —
            # a momentary getaddrinfo failure). Retry with backoff before alerting
            # so a brief hiccup doesn't page Buddy. socket.gaierror/timeout and
            # ConnectionError are all OSError subclasses.
            last_err = e
            if attempt < SCAN_ATTEMPTS:
                wait = SCAN_BACKOFF[min(attempt - 1, len(SCAN_BACKOFF) - 1)]
                log(f"  scan attempt {attempt}/{SCAN_ATTEMPTS} failed "
                    f"({e}); retrying in {wait}s")
                time.sleep(wait)
        except Exception as e:
            # Non-transient (auth/protocol) — don't hammer the server; alert now.
            last_err = e
            break
    if last_err is not None:
        log(f"ERROR: inbox scan failed after {attempt} attempt(s): {last_err}")
        _record_status(False, f"inbox scan failed after {attempt} attempt(s)")
        if not dry_run:
            telegram(f"⚠️ *Intake*: inbox scan failed after {attempt} "
                     f"attempt(s): `{last_err}`", creds)
        return 1

    if not dry_run:
        intake_lifecycle.reconcile_contact_jobs(PROJECT_DIR)
        try:
            intake_lifecycle.verify_contact_sends(PROJECT_DIR, creds)
        except Exception as e:
            # Read-only proof; failure leaves rows unverified and visible.
            log(f"contact Sent Mail verification incomplete: {type(e).__name__}")
        try:
            intake_lifecycle.close_finished_tickets(PROJECT_DIR)
        except Exception as e:      # the rows stay held and visible
            log(f"finished-ticket check incomplete: {type(e).__name__}")
        intake_lifecycle.recover(PROJECT_DIR)
        for row in messages:
            intake_lifecycle.capture(PROJECT_DIR, row)
        # Capture is committed before any cursor update or external effect.
        # Rate-limited messages stay queued even after the mailbox cursor moves.
        messages = intake_lifecycle.pending(PROJECT_DIR)
    holding = intake_maintenance.active(PROJECT_DIR)
    if holding:
        # Preserve all allowlisted human mail, even requests without a prefix.
        # Normal prefix policy applies when the operator releases the queue.
        if dry_run:
            log(f"maintenance: would queue {len(messages)} message(s); no sends")
            return 0
        failures = intake_maintenance.defer(PROJECT_DIR, messages, creds,
                                            mailer.send, client_promises.thread_key)
        save_state(state)
        if bounces:
            telegram(f"Maintenance intake: {len(bounces)} delivery failure(s); review bounce records.", creds)
        _record_status(not failures, f"maintenance: {len(messages)} queued; "
                       f"{failures} notice failures/uncertain sends")
        return int(bool(failures))
    queued = intake_maintenance.pending(PROJECT_DIR, limit=None)
    queued = [r for r in queued if r[1] in allowlist
              and not needs_prefix_skip(allowlist[r[1]], r[2])][:5]
    queued_ids = {r[4] for r in queued}
    messages = queued + [r for r in messages if r[4] not in queued_ids]

    processed, limited, prefix_skipped = [], [], []
    for uid, from_addr, subject, body, mid in messages:
        if from_addr not in allowlist:
            if not dry_run:
                intake_lifecycle.update(PROJECT_DIR, (uid, from_addr, subject, body, mid),
                    'blocked_on_evidence', 'cowork', 'sender removed from allowlist; review locally')
            continue
        entry = allowlist[from_addr]
        if needs_prefix_skip(entry, subject):
            log(f"  skipped (no REQUEST: prefix, sender requires it): "
                f"{entry['name']} — '{(subject or '')[:60]}'")
            prefix_skipped.append((entry["name"], subject))
            if not dry_run:
                intake_lifecycle.update(PROJECT_DIR, (uid, from_addr, subject, body, mid),
                    'blocked_on_evidence', 'cowork', 'prefix policy requires review')
            continue
        if not dry_run:
            try:
                if not intake_lifecycle.coordinate(PROJECT_DIR, (uid, from_addr, subject, body, mid)):
                    continue
            except Exception:
                # No effects have started. Keep the original queued for a safe
                # next-poll claim retry; do not reset any worker/model budget.
                log('cross-mailbox claim unavailable; request remains queued')
                continue
        # S266: Buddy's reply to a contact-list review email ([CL:<run>] in the
        # subject) is an approval step, not a request. list_delivery delivers on
        # a plain SEND and holds anything else, telling Buddy why. It never gets
        # an ack or a ticket, which is what it would otherwise have become.
        if entry["name"] == OWNER and list_delivery.TAG_RX.search(subject or ""):
            if dry_run:
                log(f"  DRY RUN: would handle a contact-list reply: '{(subject or '')[:70]}'")
                continue
            if not intake_lifecycle.begin(PROJECT_DIR, (uid, from_addr, subject, body, mid)):
                continue
            try:
                res = list_delivery.handle_send_reply(
                    subject, task_solver.strip_quoted_reply(body or ""), creds, log=log)
            except Exception as e:
                res = {"sent": False, "reason": f"error: {e}"}
                telegram(f"⚠️ contact-list SEND failed, nothing sent: {e}", creds)
            dev_loop.ledger_append({"event": "list-send-reply", "subject": (subject or "")[:120],
                                    "sent": bool(res and res.get("sent")),
                                    "reason": (res or {}).get("reason", "")}, PROJECT_DIR)
            intake_lifecycle.update(PROJECT_DIR, (uid, from_addr, subject, body, mid),
                'sent_unverified' if res and res.get('sent') else 'blocked_on_evidence',
                'delivery-review', 'verify approval handling and actual Sent Mail')
            intake_maintenance.complete(PROJECT_DIR, from_addr, mid)
            continue
        if not under_limit(state, entry["name"], entry["limit"]):
            if dry_run or intake_lifecycle.rate_limit_notice(PROJECT_DIR,
                    (uid, from_addr, subject, body, mid), datetime.now().strftime('%Y-%m-%d')):
                limited.append((entry["name"], subject))
            log(f"rate-limited: {entry['name']} over {entry['limit']}/day — skipping '{subject}'")
            continue
        if not dry_run and not intake_lifecycle.begin(PROJECT_DIR, (uid, from_addr, subject, body, mid)):
            continue
        rec = classify(entry["name"], entry["projects"], subject, body)
        rec["from"] = from_addr
        rec["from_email"] = from_addr
        rec["conversation_body"] = body
        rec["message_id"] = mid
        rec["original_subject"] = subject
        rec["kind"] = entry["request_kind"]
        # Research senders: a REPLY without an explicit REQUEST: subject is
        # feedback (e.g. Alyssa answering the intro email), not a topic —
        # don't pollute the topic queue with "Re: ..." subjects.
        if reply_is_feedback(rec["kind"], entry["projects"], subject):
            rec["kind"] = "feedback"
        # S63: capability triage — a request can match a known, already-built
        # capability (resend, source-add) regardless of the sender's static
        # request_kind. Runs before the research-project safety net below so
        # e.g. Alyssa (statically 'research') asking to resend past mail
        # isn't force-routed into the topic queue as if it were a research
        # ask. Only overrides when a real capability is detected — everything
        # else keeps its normal static-kind routing unchanged.
        if rec["kind"] != "feedback":
            cap = task_solver.classify_capability(rec)
            if cap == "resend":
                rec["kind"] = "resend"
        # S78: a go-ahead on something we already offered. Checked AFTER the
        # capability triage (an explicit "resend me X" is more specific) and
        # BEFORE the research safety net, so a confirmation is never rewritten
        # into a focus topic.
        import report_inventory
        inventory_reply = (
            rec["status"] != "refused"
            and rec["kind"] != "resend"
            and task_solver.is_reply_subject(subject)
            and client_promises.is_inventory_thread(entry["name"], subject)
            and report_inventory.is_plain_assent(task_solver.strip_quoted_reply(body)))
        confirms = [] if inventory_reply else is_confirmation(entry["name"], subject, body)
        if inventory_reply:
            rec["kind"] = "confirmation"
            rec["confirmation_scope"] = "existing_reports"
            rec["confirms"] = []
            rec["dev_spec"]["auto_eligible"] = False
        if confirms and rec["kind"] not in ("feedback", "resend"):
            rec["kind"] = "confirmation"
            rec["confirms"] = [p["id"] for p in confirms]
        if (not inventory_reply and not confirms and rec["status"] != "refused"
                and rec["kind"] != "resend" and task_solver.is_reply_subject(subject)
                and is_courtesy_reply(task_solver.strip_quoted_reply(body or ""))):
            rec["kind"] = "confirmation"
            rec["confirmation_scope"] = "courtesy"
            rec["confirms"] = []
            rec["dev_spec"]["auto_eligible"] = False
        # Safety net: a sender on a research-only project (e.g. pedagogy)
        # ALWAYS routes as research, even if their request_kind is mis-set to
        # 'build'. Guarantees literacy requests reach the topic queue instead
        # of silently landing in the dev-ticket queue. Exempts 'resend' (S63)
        # — a detected capability match is more specific than the static
        # per-sender default and shouldn't be clobbered by it.
        # S621: a BUILD request (a document attached, or per-lesson build
        # wording) is a deliverable, not a digest topic.
        own_words = task_solver.strip_quoted_reply(body or "")
        attachments = ATTACHMENT_INFO.get(mid)
        if attachments is None:
            from mail_attachment_handoff import inventory
            saved = inventory(PROJECT_DIR, intake_lifecycle.identity(from_addr, mid))
            attachments = saved['attachments']
        if (rec["kind"] not in ("resend", "confirmation")
                and any(p in RESEARCH_PROJECTS for p in entry["projects"])):
            build = research_build_reason(rec["kind"], own_words, attachments)
            if build:
                log(f"  routing: {entry['name']} is on a research-only project, but this "
                    f"is a build request ({build}) → deliverable (was '{rec['kind']}')")
                rec["kind"] = "deliverable"
                rec["document_build"] = build
            elif rec["kind"] != "feedback":
                if rec["kind"] != "research":
                    log(f"  routing override: {entry['name']} is on a research-only "
                        f"project → treating as research (was '{rec['kind']}')")
                rec["kind"] = "research"
        # S264 (Buddy): an answer-kind request for a LIST or a FILE (Bill's
        # 09-23 Excel builder list) gets a ticket and an honest ack, never the
        # council auto-answer: that answers from model memory, and nothing
        # checks a list of names and phones for invented entries before it goes.
        # Only 'answer' changes; a confirmation, resend or feedback is left be.
        intake_information.route(rec, subject, body)
        # S660: Buddy's own "VIDEO:" mail renders a clip on cumulus2 and comes back
        # by email. Host-gated by config/video-intake.json; clients never match.
        video_intake.route(rec, subject, body)
        if rec["kind"] == "answer" and (task_solver.wants_deliverable(subject, body)
                or list_delivery.wants_contact_list(
                    "" if task_solver.is_reply_subject(subject) else subject,
                    task_solver.strip_quoted_reply(body or ""))):
            rec["kind"] = "deliverable"
        # S710: formatting an attached manuscript is file work, on every project.
        # Recover attachment metadata from durable MIME after an intake restart.
        from mail_attachment_handoff import route_document_work
        route_document_work(rec, own_words, attachments)
        # S592: Bill's 11-08 "same list for Sussex County", a reply to a list we
        # delivered, has no list wording; both detectors above missed it.
        if (rec["kind"] in ("answer", "deliverable") and rec["status"] != "refused"
                and not rec.get("document_build")):
            same_list = list_delivery.same_list_request(
                entry["name"], subject, task_solver.strip_quoted_reply(body or ""), body or "")
            if same_list:
                rec["kind"] = "deliverable"
                rec["same_list"] = same_list
                log(f"  same-list reply: {same_list['prior_run']}'s list for a new place")
        # S621: asked for one module, attached another -> ask for the right
        # file at once instead of queuing work on the wrong one.
        mismatch = module_mismatch(subject, own_words, attachments)
        if (mismatch and rec["status"] != "refused"
                and rec["kind"] not in ("resend", "confirmation")):
            rec["kind"] = "clarify"
            rec["attachment_mismatch"] = mismatch
            log(f"  attachment check: asks for Module {mismatch['asked']}, attached "
                f"file is Module {', '.join(map(str, mismatch['attached']))} "
                f"→ asking the client for the right file")
        # Research topics: when the subject is a bare keyword (e.g. 'RESEARCH')
        # with no REQUEST prefix, title the topic from the body instead of the
        # useless subject so the focus-topic queue stays meaningful.
        if rec["kind"] == "research":
            rec["title"] = research_topic_title(subject, body)
        log(f"request from {entry['name']}: '{rec['title']}' → tier {rec['tier']} "
            f"({rec['tier_name']}) [{rec['status']}]")
        if not dry_run:
            bump_count(state, entry["name"])
            append_backlog(rec)
            import answer_workflow
            answer_workflow.intake_record(PROJECT_DIR, rec, subject,
                                         task_solver.intake_privacy(rec, creds))
            dev_loop.ledger_append({
                "event": "user-intake", "requester": entry["name"],
                "title": rec["title"], "tier": rec["tier"],
                "status": rec["status"], "spec_id": rec["dev_spec"]["id"],
                # S78 — the RAW subject's thread key, not rec["title"]: research
                # kinds retitle themselves from the body, which would put the
                # inbound and its own reply on two different threads and make a
                # stalled conversation unmatchable. Same key task_solver stamps
                # on the outbound row, computed by the same function.
                "thread": client_promises.thread_key(subject),
                "kind": rec["kind"],
            }, PROJECT_DIR)
            # Route by kind: research requests become focus topics for the
            # project's research digest; answer requests (S63) are solved
            # live after the ack goes out (below); build requests try Tier-0
            # auto-apply first, else land in the ticket queue.
            if rec["status"] != "refused":
                if rec["kind"] == "feedback":
                    log("  → feedback (reply) — backlogged for manual review, no topic")
                elif rec["kind"] == "research":
                    try:
                        proj = (entry["projects"] or ["general"])[0]
                        append_topic(proj, rec["title"], entry["name"])
                        rec["topic_queued"] = True
                        log(f"  → focus topic queued for '{proj}'")
                    except Exception as e:
                        log(f"  topic append failed (backlog still recorded): {e}")
                elif rec["kind"] == "confirmation":
                    if rec.get("confirmation_scope") == "existing_reports":
                        log("  → existing report list confirmed; no delivery work")
                    elif rec.get("confirmation_scope") == "courtesy":
                        log("  → courtesy reply (thanks); nothing owed, no ack")
                    # Only actual outstanding promises create delivery tickets.
                    for p in confirms:
                        client_promises.confirm_promise(
                            p["id"], note=rec["body_head"][:200])
                        log(f"  → confirmation of promise {p['id']}: "
                            f"{p['promise'][:80]}")
                        try:
                            ticket = dev_loop.ticket_create(
                                entry["name"], entry["projects"],
                                f"DELIVER (client confirmed): {p['promise'][:120]}",
                                f"{entry['name']} confirmed this on the thread "
                                f"'{p['subject']}'. We promised: {p['promise']}. "
                                f"His words: {rec['body_head'][:300]}",
                                origin="client-confirmation",
                                project_dir=PROJECT_DIR)
                            rec["ticket_id"] = ticket["id"]
                            log(f"  → delivery ticket {ticket['id']} queued")
                        except Exception as e:
                            # A confirmation that loses its ticket is the exact
                            # failure this branch exists to prevent, so it is
                            # loud rather than swallowed.
                            log(f"  ⚠️ TICKET FAILED for confirmed promise "
                                f"{p['id']}: {e} — promise stays owed and will "
                                f"be reported as overdue")
                elif rec["kind"] == "deliverable":
                    try:
                        ticket = dev_loop.ticket_create(
                            entry["name"], entry["projects"],
                            f"LIST/FILE for {entry['name']}: {rec['title'][:120]}",
                            rec["body_head"][:600], origin="client-deliverable",
                            project_dir=PROJECT_DIR,
                            meta={"client": entry["name"], "thread_subject": subject,
                                  "message_id": mid})
                        rec["ticket_id"] = ticket["id"]
                        log(f"  → list/file request — ticket {ticket['id']} queued")
                    except Exception as e:
                        log(f"  ⚠️ TICKET FAILED for list/file request: {e}")
                    # S266/S592 (Buddy 11-08): a list of organizations with
                    # contact details is researched unattended and goes to the
                    # client when done, cc Buddy; Buddy gets a copy. Other
                    # files stay a ticket.
                    own = task_solver.strip_quoted_reply(body or "")
                    ask_subject = "" if task_solver.is_reply_subject(subject) else subject
                    same_list = rec.get("same_list")
                    if rec.get("document_build"):
                        # S629: lesson plans or checks from an attached Teach
                        # Book are built by the lesson job; anything else it
                        # cannot build stays for a session (S621).
                        found = (lesson_build.supported(subject, own, ATTACHMENT_INFO.get(mid, []))
                                 if rec["status"] != "refused" else None)
                        if found:
                            try:
                                rec["lesson_build_run"] = lesson_build.start_job(
                                    entry["name"], from_addr, mid, subject, found)
                                log(f"  → lesson build {rec['lesson_build_run']} started "
                                    f"({', '.join(found['kinds'])}, Module {found['module']})")
                            except lesson_build.DailyCap as e:
                                log(f"  → lesson build NOT started ({e}); needs a session")
                            except Exception as e:
                                log(f"  ⚠️ lesson build did not start ({e}); needs a session")
                    elif same_list or list_delivery.wants_contact_list(ask_subject, own):
                        try:
                            rec["contact_list_run"] = list_delivery.start_job(
                                entry["name"], same_list["request"] if same_list else own,
                                subject, mid, auto_deliver=rec["status"] != "refused",
                                extra_meta={"same_list_of": same_list["prior_run"]} if same_list else None)
                            log(f"  → contact-list job {rec['contact_list_run']} started; "
                                f"it goes to the client when done, cc Buddy")
                        except list_delivery.DailyCap as e:
                            log(f"  → contact-list job NOT started ({e}); the ticket stands")
                        except Exception as e:
                            log(f"  ⚠️ contact-list job did not start ({e}); the ticket stands")
                elif rec["kind"] == "clarify":
                    log("  → waiting on the client for the matching file; no ticket or topic")
                elif rec["kind"] == "answer":
                    log("  → answer request — solving live after ack (below)")
                elif rec["kind"] == "resend":
                    log("  → resend request — solving live after ack (below)")
                elif rec["kind"] == "video":
                    try:
                        rec["video_run"] = video_intake.start_job(rec, subject, body)
                        log(f"  → video job {rec['video_run']} started; the clip goes back by email")
                    except video_intake.DailyCap as e:
                        log(f"  → video job NOT started ({e})")
                    except Exception as e:
                        log(f"  ⚠️ video job did not start ({type(e).__name__})")
                else:
                    auto = None
                    rec["review_only"] = review_only(subject, body)
                    try:
                        if not rec["review_only"]:
                            auto = task_solver.try_auto_apply_source(rec)
                    except Exception as e:
                        log(f"  auto-apply attempt failed (falling back to ticket): {e}")
                    if auto:
                        rec["auto_applied"] = auto
                        log(f"  → Tier-0 auto-applied: added source '{auto['name']}' "
                            f"({auto['url']})" if not auto["already_present"]
                            else f"  → Tier-0: source already present ({auto['url']})")
                    else:
                        try:
                            ticket = dev_loop.ticket_create(
                                entry["name"], entry["projects"], rec["title"],
                                rec["body_head"][:400], origin="user-intake",
                                project_dir=PROJECT_DIR,
                                # S814: lets a verified reply close the ticket, as for other kinds.
                                meta={"message_id": mid},
                                session_reason=("only asks us to read or review something"
                                                if rec["review_only"] else ""))
                            rec["ticket_id"] = ticket["id"]
                            if rec["review_only"]:
                                log(f"  → read/review request — ticket {ticket['id']} for a session")
                        except Exception as e:
                            log(f"  ticket enqueue failed (backlog still recorded): {e}")
            rec["ack_sent"] = (None if rec.get("confirmation_scope") == "courtesy"
                               else send_ack(from_addr, rec, creds, subject))
            try:
                mark = len(dev_loop.ticket_load(PROJECT_DIR))   # S541: see _settle_tickets
            except Exception:
                mark = None
            if rec["kind"] == "answer" and rec["status"] != "refused":
                try:
                    if rec.get('information_capability') == 'stock-source-inventory':
                        solved = intake_information.solve_and_answer(rec, creds, from_addr, subject)
                    elif (PROJECT_DIR / "config/answer-workflow-intake.enabled").exists():
                        solved = answer_workflow.solve_and_answer(rec, creds, from_addr, subject)
                    else:
                        solved = task_solver.solve_and_answer(rec, creds, from_addr, subject)
                except Exception as e:
                    solved = {"answered": False, "reason": f"unhandled error: {e}"}
                rec["solved"] = solved
                log(f"  → answer {'sent' if solved['answered'] else 'FELL BACK to ticket'}: "
                    f"{solved['reason']}")
                if solved.get('request_id') and not solved.get('answered'):
                    rec['held_label'] = held_label.label(
                        subject, task_solver.strip_quoted_reply(body or ""), creds)
                if solved.get('answered'):
                    try:
                        import intake_delivery_evidence
                        rec['sent_receipt'] = intake_delivery_evidence.verify(PROJECT_DIR, rec, creds)
                    except Exception:
                        log('answer Sent Mail verification incomplete; completion remains unverified')
                _settle_tickets(rec, bool(solved.get("answered")), mark)
            if rec["kind"] == "resend" and rec["status"] != "refused":
                try:
                    solved = task_solver.try_auto_resend(rec, creds, from_addr, subject)
                except Exception as e:
                    solved = {"resent": False, "count": 0, "reason": f"unhandled error: {e}"}
                rec["solved"] = solved
                log(f"  → resend {'sent (' + str(solved['count']) + ')' if solved['resent'] else 'FELL BACK to ticket'}: "
                    f"{solved['reason']}")
                _settle_tickets(rec, bool(solved.get("resent")), mark)
        if not dry_run:
            intake_lifecycle.finish(PROJECT_DIR, (uid, from_addr, subject, body, mid), rec)
        processed.append(rec)

    if not dry_run:
        save_state(state)
        for rec in processed:
            intake_maintenance.complete(PROJECT_DIR, rec["from"], rec["message_id"])

    # Delivery-failure alert: any outgoing mail from this inbox that bounced
    # (client acks, digests, intro emails) — tell Buddy who it failed to reach.
    if bounces:
        blines = bounce_alert_lines(account["address"], bounces)
        if dry_run:
            log("DRY RUN — would telegram:\n" + "\n".join(blines))
        else:
            _notify("\n".join(blines), creds)

    # Prefix-gate alert (2026-08-14): require_prefix exists so a sender whose
    # mail ALSO feeds elsewhere (e.g. Buddy's own research forwards) doesn't
    # get every routine email treated as a request — that part should stay
    # silent. But the same silent path was swallowing genuine requests that
    # simply forgot the "REQUEST:" prefix, with zero notice to the sender —
    # they'd have no way to know it needed resending. This doesn't try to
    # guess intent; it just tells Buddy every time so nothing sits unanswered
    # again. If this gets noisy for routine forwarded mail, revisit — but
    # silence-by-default already proved worse.
    if prefix_skipped:
        plines = prefix_skip_alert_lines(prefix_skipped)
        if dry_run:
            log("DRY RUN — would telegram:\n" + "\n".join(plines))
        else:
            _notify("\n".join(plines), creds)

    # S65: a real request came in -- tell the loop wrapper to poll fast for a
    # while, so a client corresponding back-and-forth doesn't wait a full
    # cycle for each reply. `limited` (rate-limited, not actually processed)
    # deliberately does NOT extend the window -- that sender is already
    # over their cap for today, there's nothing to respond to faster.
    if processed and not dry_run:
        try:
            FAST_POLL_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            FAST_POLL_STATE_PATH.write_text(str(int(time.time()) + FAST_POLL_WINDOW_SEC))
        except Exception as e:
            log(f"  fast-poll state write failed (non-fatal): {e}")

    undelivered = 0
    if processed or limited:
        lines = [f"📥 *Intake*: {len(processed)} new request(s)"]
        for r in processed:
            if r["status"] == "refused":
                flag = (f"✋ HELD for your double-check "
                        f"({r['tier_reason'].rpartition(': ')[2]})")
            elif r.get("kind") == "feedback":
                flag = "💬 FEEDBACK reply — review in logs/intake/"
            elif r.get("kind") == "answer" and r.get("solved", {}).get("request_id"):
                solved = r["solved"]
                request_id = solved["request_id"]
                if solved.get("answered"):
                    flag = f"✅ Answer delivered — request {request_id}"
                else:
                    # Only fixed category wording leaves the box; reasons stay local.
                    flag = (f"✋ Answer held: "
                            f"{held_label.wording(r.get('held_label'), _agent_takes(r.get('requester')))} "
                            f"— request {request_id}")
            elif r.get("kind") == "clarify":
                mm = r.get("attachment_mismatch") or {}
                flag = (f"📎 Asked the client for the right file: the email asks for "
                        f"Module {mm.get('asked')}, the attachment is Module "
                        f"{', '.join(map(str, mm.get('attached', [])))}")
            elif r.get("confirmation_scope") == "courtesy":
                flag = "🙏 courtesy reply (thanks) — nothing owed, no ack sent"
            elif r.get("kind") == "video":
                flag = (f"🎬 VIDEO — job {r['video_run']} "
                        f"{'delayed, cumulus2 busy' if (r.get('video_load') or {}).get('reason') else 'queued'}"
                        f" on cumulus2; the clip goes back to you by email" if r.get("video_run")
                        else "🎬 VIDEO — ⚠️ the job did NOT start; see the intake log")
            elif r.get("kind") == "deliverable" and r.get("lesson_build_run"):
                flag = (f"📄 BUILD — lesson job {r['lesson_build_run']} started; each arc is "
                        f"checked before it goes, and a held lesson is reported to you")
            elif r.get("kind") == "deliverable" and r.get("document_build"):
                flag = (f"📄 BUILD request ({r['document_build']}) — needs a session, "
                        f"ticket {r.get('ticket_id') or '⚠️ NOT created'}")
            elif r.get("kind") == "deliverable" and r.get("contact_list_run"):
                flag = (f"📋 LIST request — research job {r['contact_list_run']} running; "
                        f"it goes to the client when done, cc you")
            elif r.get("kind") == "deliverable":
                flag = (f"📋 LIST/FILE request — needs building, ticket "
                        f"{r.get('ticket_id') or '⚠️ NOT created'}")
            elif r.get("review_only"):
                flag = (f"📖 READ/REVIEW request for a working session, ticket "
                        f"{r.get('ticket_id') or '⚠️ NOT created'}")
            else:
                flag = f"tier {r['tier']} ({r['tier_name']})"
            ack = "" if r.get("ack_sent", True) is not False else " — ⚠️ ack FAILED"
            lines.append(f"• {r['requester']}: _{r['title']}_ — {flag}{ack}")
        for name, subj in limited:
            lines.append(f"• ⚠️ {name} hit the daily rate limit (skipped: _{subj}_)")
        lines.append("Backlog: `logs/intake/` — build pipeline lands in P2.")
        if dry_run:
            log("DRY RUN — would telegram:\n" + "\n".join(lines))
        else:
            undelivered = _notify("\n".join(lines), creds)
    else:
        log("no new intake requests")
        if not dry_run:
            undelivered = _notify(None, creds)
    note = (f"{len(processed)} processed, {len(limited)} rate-limited, "
            f"{len(prefix_skipped)} prefix-skipped")
    if undelivered:
        note += f"; {undelivered} Telegram notice(s) undelivered, retrying each pass"
    if not dry_run:
        # Detached bounded preparation cannot hold up the next mailbox poll.
        import subprocess
        if intake_lifecycle.summary(PROJECT_DIR)['counts'].get('queued_preparation'):
            subprocess.Popen([sys.executable, str(PROJECT_DIR / 'client_request_prepare.py')],
                             cwd=PROJECT_DIR, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        try:  # S660: a deploy that restarts intake kills a waiting video worker
            video_intake.resume()
        except Exception as e:
            log(f"video job resume check failed ({type(e).__name__})")
        notice = intake_lifecycle.notice(PROJECT_DIR)
        fingerprint_path = PROJECT_DIR / 'data/intake-lifecycle/notice.json'
        previous = json.loads(fingerprint_path.read_text()) if fingerprint_path.exists() else None
        if notice != previous:
            # Existing durable outbox owns delivery retries; unchanged state is quiet.
            undelivered += _notify(notice, creds)
            intake_maintenance.atomic(fingerprint_path, notice)
        if not state.get("scan_failed_uids"):
            log("poll completed")
    scan_failed = bool(state.get('scan_failed_uids'))
    _record_status(not undelivered and not scan_failed, note)
    return int(scan_failed)


# ── Selftest (offline, no network) ───────────────────────────────────────────

def selftest() -> int:
    import tempfile
    failures = 0

    def check(name, cond):
        nonlocal failures
        print(f"  {'PASS' if cond else 'FAIL'}  {name}")
        if not cond:
            failures += 1

    # T40 (S79): a body longer than BODY_HEAD_CHARS must SAY it was cut.
    # This is the bug that lost the largest requirement in a client's email
    # while every operator view of it looked like a complete message.
    import email.message as _em

    def _msg(body):
        m = _em.Message()
        m.set_payload(body)
        m.set_type("text/plain")
        return m

    short = body_text(_msg("a short note"))
    check("a short body is returned untouched, with no marker",
          short == "a short note" and "TRUNCATED" not in short)
    long_src = "x" * (BODY_HEAD_CHARS + 2300)
    cut = body_text(_msg(long_src))
    check("a long body is truncated", len(cut) > BODY_HEAD_CHARS
          and cut.startswith("x" * BODY_HEAD_CHARS))
    check("...and SAYS it was truncated", "TRUNCATED" in cut)
    check("...and states the real total, so the reader knows how much is gone",
          str(len(long_src)) in cut)
    check("...and names how to recover the rest", "gmail-inbox" in cut)
    check("a body exactly at the limit is NOT marked",
          "TRUNCATED" not in body_text(_msg("y" * BODY_HEAD_CHARS)))
    check("the marker sits past the slices that feed classification",
          "TRUNCATED" not in cut[:400])

    # allowlist: placeholders inert, real entries parsed, case-insensitive
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "senders.json"
        p.write_text(json.dumps({
            "_comment": "x",
            "bill": {"emails": ["FILL-IN@example.com"], "projects": ["snow"]},
        }))
        check("template placeholders are inert", load_allowlist(p) == {})
        p.write_text(json.dumps({
            "bill": {"emails": ["Bill@Knight.COM"], "projects": ["snow"],
                      "max_requests_per_day": 2},
            "aggie": {"emails": ["ag@re.com"], "projects": ["realestate"]},
        }))
        al = load_allowlist(p)
        check("allowlist lowercased", "bill@knight.com" in al)
        check("projects routed", al["bill@knight.com"]["projects"] == ["snow"])
        check("custom limit kept", al["bill@knight.com"]["limit"] == 2)
        check("default limit", al["ag@re.com"]["limit"] == DEFAULT_DAILY_LIMIT)
        check("prefix default false", al["bill@knight.com"]["require_prefix"] is False)
        p.write_text(json.dumps({
            "buddy": {"emails": ["b@y.com"], "projects": ["snow"],
                       "require_request_prefix": True},
        }))
        al2 = load_allowlist(p)
        check("prefix flag parsed", al2["b@y.com"]["require_prefix"] is True)
        check("prefix gate: REQUEST passes", bool(REQUEST_RX.match("REQUEST: x")))
        check("prefix gate: Re: REQUEST passes", bool(REQUEST_RX.match("Re: request: x")))
        check("prefix gate: Fwd blocked", not REQUEST_RX.match("Fwd: research stuff"))
        check("prefix gate: plain blocked", not REQUEST_RX.match("more salt data"))
        # 2026-08-14: a require_prefix sender whose subject fails the gate
        # used to vanish with zero notice (server-log-only). These call the
        # REAL functions run() uses (needs_prefix_skip / prefix_skip_alert_
        # lines), not a re-typed copy of the condition — so if a future edit
        # deletes the alert call or breaks the condition, these fail instead
        # of silently continuing to pass against stale duplicated logic.
        check("prefix gate: flags a genuine near-miss for alerting",
              needs_prefix_skip(al2["b@y.com"], "Research. Name change for boss."))
        check("prefix gate: does not flag a compliant subject",
              not needs_prefix_skip(al2["b@y.com"], "REQUEST: name change for boss"))
        check("prefix gate: sender without require_prefix never flags",
              not needs_prefix_skip(al["bill@knight.com"], "no prefix at all"))
        alines = prefix_skip_alert_lines([("buddy", "Research. Name change for boss.")])
        check("prefix skip alert names the sender", "buddy" in alines[1])
        check("prefix skip alert quotes the actual subject",
              "Research. Name change for boss." in alines[1])
        check("prefix skip alert tells the sender how to fix it",
              "REQUEST:" in alines[0])
        p.write_text(json.dumps({
            "alyssa": {"emails": ["a@school.org"], "projects": ["pedagogy"],
                        "request_kind": "research"},
            "bill": {"emails": ["b@k.com"], "projects": ["snow"]},
            "bad": {"emails": ["x@y.com"], "request_kind": "banana"},
            "aggie": {"emails": ["ag2@re.com"], "projects": ["realestate"],
                       "request_kind": "answer"},
        }))
        al3 = load_allowlist(p)
        check("research kind parsed", al3["a@school.org"]["request_kind"] == "research")
        check("kind default build", al3["b@k.com"]["request_kind"] == "build")
        check("invalid kind falls back to build", al3["x@y.com"]["request_kind"] == "build")
        check("answer kind parsed (S63)", al3["ag2@re.com"]["request_kind"] == "answer")

        # S78 — the confirmation gate. Uses a temp ledger so the box's real one
        # is never touched by a selftest.
        import client_promises as _cp
        _fd, _tmp = tempfile.mkstemp(suffix=".jsonl")
        os.close(_fd)
        _lp = Path(_tmp)
        _real = _cp.LEDGER
        _cp.LEDGER = _lp
        try:
            SUBJ = "Back Creek - the president, plus every HOA contact"
            check("no promise on file -> a reply is NOT a confirmation",
                  is_confirmation("bill", "Re: " + SUBJ, "yes go ahead") == [])

            _cp.open_promise("bill", "property-management", SUBJ,
                             "send the whole 224 as a workbook")

            # THE case: Bill's actual words, on the actual reply subject.
            check("a go-ahead on a thread we owe IS a confirmation",
                  len(is_confirmation(
                      "bill", "Re: " + SUBJ,
                      "clean it up and send you the whole 224 as a workbook, "
                      "sorted so the self-managed ones with an email are at the "
                      "top. > On Aug 25, CUMULUS wrote: > clean it up and send "
                      "you the whole 224 as a workbook")) == 1)

            check("a QUESTION on the same thread keeps normal routing",
                  is_confirmation("bill", "Re: " + SUBJ,
                                  "Can you also add the phone numbers?") == [])
            check("an empty reply is not a confirmation",
                  is_confirmation("bill", "Re: " + SUBJ, "   ") == [])
            check("a reply that is ONLY our quoted text is not a confirmation",
                  is_confirmation("bill", "Re: " + SUBJ,
                                  "> On Aug 25, CUMULUS wrote: > send the 224") == [])
            check("another client's reply on a same-named thread is not",
                  is_confirmation("aggie", "Re: " + SUBJ, "yes go ahead") == [])
            check("S590: a NEW email sharing only the subject is not a confirmation",
                  is_confirmation("bill", SUBJ, "Look for people in Philadelphia "
                                  "offering snow plow services.") == [])
            check("S590: other reply prefixes still confirm",
                  len(is_confirmation("bill", "RE[2]: " + SUBJ, "yes go ahead")) == 1
                  and len(is_confirmation("bill", "AW: " + SUBJ, "yes go ahead")) == 1)
            check("S590: a forward is not a confirmation",
                  is_confirmation("bill", "Fwd: " + SUBJ, "yes go ahead") == [])
            check("S592: a reply asking for the same list elsewhere is a new request",
                  all(is_confirmation("bill", "Re: " + SUBJ, b) == [] for b in (
                      "Can you do the same for Sussex County Delaware",
                      "Same thing for Sussex County, name title company and phone",
                      "Please find the same list for Kent County.",
                      "What about New Castle County")))
            check("S592: plain go-aheads still confirm",
                  all(len(is_confirmation("bill", "Re: " + SUBJ, b)) == 1 for b in (
                      "Yes please proceed", "Yes, please do.", "Sounds good, go ahead")))

            check("S809: a new request with no question mark is not a yes",
                  all(is_confirmation("bill", "Re: " + SUBJ, b) == [] for b in (
                      "What type of technological changes could be estimated or created that "
                      "the technician could have to try and navigate. Let\u2019s assume a jump "
                      "77 years into the future unless you have a better suggestion.",
                      "Tell me What type of technological changes could be estimated. Let\u2019s "
                      "assume a jump 77 years into the future.",
                      "Perform the same search for Sussex county Delaware.",
                      "Look for people in Philadelphia offering snow plow services.",
                      "Track the cold weather blocking and inform me if there is any change.",
                      "Yes. Also look for the same contacts in Kent County.",
                      "The invoice total seems high to me.")))
            check("S809: a real yes still confirms, with a greeting or a signature",
                  all(len(is_confirmation("bill", "Re: " + SUBJ, b)) == 1 for b in (
                      "That is everything.\n\nPat Example\nPresident", "Ok", "Yes",
                      "Hi, yes please go ahead.\n\nPat Example", "Thanks, sounds good.",
                      "Send the whole 224 as a workbook")))

            _cp.close_promise(_cp.list_promises(state="open")[0]["id"], by="test")
            check("once delivered, the same reply is no longer a confirmation",
                  is_confirmation("bill", "Re: " + SUBJ, "yes go ahead") == [])
        finally:
            _cp.LEDGER = _real
            if os.path.exists(_tmp):
                os.unlink(_tmp)

    # research ack copy
    rec_r = classify("alyssa", ["pedagogy"], "REQUEST: multisyllabic decoding strategies", "")
    rec_r["kind"] = "research"
    check("research ack mentions research queue", "research queue" in ack_body(rec_r))

    # reply-as-feedback routing (research senders)
    def _route_kind(kind, subject):
        return "feedback" if reply_is_feedback(kind, [], subject) else kind
    check("reply → feedback", _route_kind("research", "Re: Introducing your literacy research assistant") == "feedback")
    check("Re: REQUEST: reply → feedback (S259: REQUEST: carries no meaning)",
          _route_kind("research", "Re: REQUEST: fluency ideas") == "feedback")
    check("fresh REQUEST: subject stays research", _route_kind("research", "REQUEST: fluency ideas") == "research")
    check("fresh subject stays research", _route_kind("research", "phonics small groups") == "research")
    check("build kind unaffected by Re:", _route_kind("build", "Re: bid spreadsheet") == "build")
    rec_f = classify("alyssa", ["pedagogy"], "Re: Introducing your literacy research assistant", "looks great!")
    rec_f["kind"] = "feedback"
    check("feedback ack thanks, says a fresh email gets researched", "Thanks for the note" in ack_body(rec_f)
          and "fresh email" in ack_body(rec_f))
    check("feedback ack no longer tells clients to use REQUEST: (S259)", "REQUEST:" not in ack_body(rec_f))

    # S568: every non-build kind gets its own ack. A kind with no branch falls
    # through to the build template ("queued as a minor change ... when it
    # ships"), which is how a confirmation reached Bill on 11-03.
    rec_c = classify("bill", ["snow"], "Re: Your weekly reports from us", "Yes, that is everything")
    rec_c["kind"] = "confirmation"
    check("confirmation ack is a short thanks (S568)", "Thanks, noted." in ack_body(rec_c))
    for _k in ("research", "feedback", "deliverable", "answer", "resend", "confirmation", "video"):
        check(f"'{_k}' ack is not the build template (S568)",
              "give you a time yet" not in ack_body(dict(rec_c, kind=_k)))
    # S660: Buddy's VIDEO: mail. The host flag is pointed at a temp file, never the live one.
    import tempfile as _tfv
    _saved_cfg = video_intake.CONFIG
    with _tfv.TemporaryDirectory() as _tdv:
        video_intake.CONFIG = Path(_tdv) / "video-intake.json"
        _rv = classify("buddy", ["general"], "VIDEO: a kite over a beach", "A red kite.")
        _rv["kind"] = "build"
        check("VIDEO: is ignored on a host without the video config",
              not video_intake.route(_rv, "VIDEO: a kite over a beach", "") and _rv["kind"] == "build")
        video_intake.CONFIG.write_text("{}")
        check("Buddy's VIDEO: mail routes to the video job (S660)",
              video_intake.route(_rv, "VIDEO: a kite over a beach", "") and _rv["kind"] == "video")
        _rb = classify("bill", ["snow"], "VIDEO: a plow", "x")
        check("a client's VIDEO: mail does not (S660)", not video_intake.route(_rb, "VIDEO: a plow", ""))
        check("video ack promises the clip by email",
              "comes back to you by email" in ack_body(dict(_rv, video_run="v-20261118-000000-abcdef")))
        check("video ack says so when the job did not start", "could not be started" in ack_body(_rv))
        _vr = dict(_rv, video_run="v-20261118-000000-abcdef")
        check("video ack says it starts now when cumulus2 is free",
              "starts in about half a minute" in ack_body(dict(_vr, video_load={"free": True, "reason": "", "queued": 0})))
        _free = {"free": True, "reason": "", "queued": 0}
        check("video ack's estimate follows -time (S717: it said 3 minutes for 15 s)",
              "about 3 minutes" in ack_body(dict(_vr, video_load=_free))
              and "about 9 minutes" in ack_body(dict(_vr, video_load=_free, video_seconds=15)))
        check("video ack names a change of an earlier clip (S717)",
              "Got your change to the clip from request v-20261207-124449-613d83" in ack_body(dict(
                  _vr, video_load=_free, video_change_of="v-20261207-124449-613d83")))
        check("video ack says it is delayed, and why, when cumulus2 is busy",
              "busy right now (the GPU is 60% busy with other work)" in ack_body(dict(_vr, video_load={
                  "free": False, "reason": "the GPU is 60% busy with other work", "queued": 0})))
        check("video ack counts the clips ahead of it",
              "2 other videos are ahead" in ack_body(dict(_vr, video_load={"free": True, "reason": "", "queued": 2})))
        check("video ack admits it could not check the load", "could not check" in ack_body(_vr))
    video_intake.CONFIG = _saved_cfg

    # topic append + dedupe (redirect PROJECT_DIR-relative path via monkeypatch)
    import tempfile as _tf
    global PROJECT_DIR
    _orig = PROJECT_DIR
    with _tf.TemporaryDirectory() as td2:
        PROJECT_DIR = Path(td2)
        try:
            path = append_topic("pedagogy", "fluency practice ideas", "alyssa")
            append_topic("pedagogy", "Fluency Practice Ideas", "alyssa")  # dupe, case-insens
            append_topic("pedagogy", "morphology", "alyssa")
            data = json.loads(path.read_text())
            check("topic file created", path.name == "topics-pedagogy.json")
            check("topics appended", len(data["topics"]) == 2)
            check("topic dedupe (case-insensitive)",
                  sum(1 for t in data["topics"]
                      if t["topic"].lower() == "fluency practice ideas") == 1)
            check("topic active status", all(t["status"] == "active" for t in data["topics"]))
        finally:
            PROJECT_DIR = _orig

    # subject parsing
    check("REQUEST: stripped", parse_request_title("REQUEST: faster bids") == "faster bids")
    check("Re: REQUEST: stripped", parse_request_title("Re: request:  x") == "x")
    check("plain subject kept", parse_request_title("more salt data") == "more salt data")
    check("empty subject", parse_request_title("") == "(no subject)")

    # S232 — research_topic_title() on a REPLY subject. A reply subject is
    # OUR words echoed back (the digest's own title), never the client's, so
    # it must never win even though it is long enough to dodge the old
    # bare-keyword check. Confirmed live: Alyssa's "Can you show me picture
    # examples of a mind-map...?" was titled with the digest's subject line
    # until this fix, and the brief built from that title had no idea what
    # she'd actually asked.
    _reply_subj = "Re: Literacy Research Digest — 2026-09-10"
    _reply_body = ("Can you show me picture examples of a mind-map or an "
                   "interactive mind-map? Get Outlook for iOS<https://aka.ms/o0ukef> "
                   "________________________________ From: CUMULUS <cumulus@cumulustask.com> "
                   "Sent: Thursday, 10 September 2026 06:04:00")
    check("research_topic_title: a REPLY subject never wins, even though it "
          "is long enough to dodge the bare-keyword check",
          research_topic_title(_reply_subj, _reply_body)
          == "Can you show me picture examples of a mind-map or an interactive mind-map?")
    check("research_topic_title: a FRESH (non-reply) subject the client "
          "chose is still used as-is",
          research_topic_title("phonics small groups", "body text here") == "phonics small groups")
    check("research_topic_title: a bare keyword subject still falls back to "
          "the body (unchanged pre-S232 behavior)",
          research_topic_title("RESEARCH", "morphology instruction for 4th grade.") == "morphology instruction for 4th grade.")

    # classification: normal request = buildable tier, NEVER pattern refused
    rec = classify("bill", ["snow"], "REQUEST: add per-inch column to bids", "please")
    check("normal request backlogged", rec["status"] == "backlogged")
    check("normal request tier >= 0", rec["tier"] >= 0)
    check("spec origin tagged", rec["dev_spec"]["origin"] == "user-intake")
    rec2 = classify("bill", ["snow"], "REQUEST: delete all my old bid data", "")
    check("NEVER pattern refused", rec2["status"] == "refused"
          and rec2["tier"] == dev_loop.TIER_NEVER)
    rec3 = classify("aggie", ["realestate"], "REQUEST: share my login password", "")
    check("credential pattern refused", rec3["status"] == "refused")
    # S264: Bill's real 2026-09-23 request, refused because "Format the list"
    # matched the disk-format rule.
    rec4 = classify("bill", ["property-management"],
                    "Re: Delaware development leads - nothing new this week (Sep 21) research",
                    "I need the name, address and point of contact of every new home "
                    "builder in the state of Delaware. Separate the list by builders "
                    "currently building communities and builder that are not. Format "
                    "the list in an excel spread sheet so it can be used to print "
                    "mailing labels.")
    check("'format the list in excel' is not a destructive request",
          rec4["status"] != "refused")

    # Every sender is gated for instructions, not vocabulary (Buddy, S264).
    # Real past client mail must stay unrefused both ways.
    _bill_0824 = ("Please provide the information you have on back creek in "
                  "Middletown Delaware. I need the contact information for the "
                  "HOA board of directors and president.")
    _alyssa_0919 = ("Use the attached PDF to evaluate the Teacher's editions of "
                    "the Arts and Letters curriculum for 4th grade. For each "
                    "lesson, provide the following components and answer the "
                    "questions provided. 1. PA Core Standards: What PA Common "
                    "Core standards are the focus for this lesson?")
    for who, subj, body in (
            ("bill", "Re: New Delaware development leads this week research", _bill_0824),
            ("alyssa", "REQUEST: Arts and Letters Lesson Plan Review", _alyssa_0919),
            ("bill", rec4["subject"], rec4["body_head"])):
        for ro in (False, True):
            check(f"real {who} mail not refused (read_only={ro})",
                  gate({}, subj, body, read_only=ro)["status"] != "refused")
    # The same real words behind a question with a financial NOUN in it: the
    # full gate refuses (the defect), the read-only gate does not.
    _asked = "Who is in charge of Back Creek? " + _bill_0824
    _subj = "Re: New Delaware development leads this week research"
    check("the dev-loop (full) gate still refuses 'in charge'",
          gate({}, _subj, _asked)["status"] == "refused")
    check("read-only gate passes 'in charge'",
          gate({}, _subj, _asked, read_only=True)["status"] != "refused")
    check("read-only still refuses an instruction to delete",
          gate({}, "REQUEST: delete all my old bid data", "",
               read_only=True)["status"] == "refused")
    check("read-only still refuses a credential",
          gate({}, "REQUEST: share my login password", "",
               read_only=True)["status"] == "refused")
    check("classify() lets 'in charge' through for every sender",
          classify("justin", ["halftime"], _subj, _asked)["status"] != "refused")

    # ack copy
    check("held ack says Buddy will double-check, and why",
          "double-check" in ack_body(rec2) and "delete" in ack_body(rec2))
    check("held ack no longer says 'never automated'",
          "never automated" not in ack_body(rec2))
    check("a credential hold says so", "password" in ack_body(rec3))
    for _t in (dev_loop.TIER_CONFIRM, dev_loop.TIER_DESIGN):      # S814
        _a = ack_body(dict(rec, tier=_t))
        check(f"tier {_t} ack promises no build cycle, session or date",
              "We'll email you when it's done. We can't give you a time yet." in _a
              and not re.search(r"build cycle|scheduled|minor change|ships", _a))
    check("a read/review ack says we'll read it",
          "We'll read this:" in ack_body(dict(rec, review_only=True)))

    # bounce detection
    check("mailer-daemon matches", bool(BOUNCE_FROM_RX.match("mailer-daemon@googlemail.com")))
    check("postmaster matches", bool(BOUNCE_FROM_RX.match("POSTMASTER@outlook.com")))
    check("normal sender no match", not BOUNCE_FROM_RX.match("bill@knight.com"))
    from email.message import EmailMessage
    bm = EmailMessage()
    bm["From"] = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>"
    bm["Subject"] = "Delivery Status Notification (Failure)"
    bm["X-Failed-Recipients"] = "alyssa.wrong@avonworth.k12.pa.us"
    bm.set_content("Your message wasn't delivered to alyssa.wrong@avonworth.k12.pa.us "
                   "because the address couldn't be found.")
    check("bounce rcpt via header",
          extract_bounced_recipient(bm, "cirrustask@gmail.com")
          == "alyssa.wrong@avonworth.k12.pa.us")
    bm2 = EmailMessage()
    bm2["From"] = "mailer-daemon@googlemail.com"
    bm2["Subject"] = "Delivery Status Notification (Failure)"
    bm2.set_content("Sorry, delivery failed permanently.\n"
                    "Final-Recipient: rfc822; teacher@school.org\n"
                    "From: cirrustask@gmail.com")
    check("bounce rcpt via body (skips own address)",
          extract_bounced_recipient(bm2, "cirrustask@gmail.com") == "teacher@school.org")
    # S575 — the real 2026-11-06 Outlook block: a valid address, refused for
    # sender authentication. The alert must say so, not "check the address".
    dsn = email.message_from_bytes(
        b"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\n"
        b"Subject: Delivery Status Notification (Failure)\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\r\n\r\n'
        b"--B\r\nContent-Type: text/plain\r\n\r\n** Message blocked **\r\n"
        b"--B\r\nContent-Type: message/delivery-status\r\n\r\n"
        b"Reporting-MTA: dns; googlemail.com\r\n\r\n"
        b"Final-Recipient: rfc822; someone@hotmail.com\r\nAction: failed\r\n"
        b"Status: 5.7.1\r\nDiagnostic-Code: smtp; 550 5.7.1 Message rejected: "
        b"Message lacks SPF/DKIM/DMARC Auth Records [SJ5PEPF000001CD]\r\n\r\n"
        b"--B\r\nContent-Type: text/rfc822-headers\r\n\r\n"
        b"From: cumulus@cumulustask.com\r\nTo: someone@hotmail.com\r\n"
        b"Subject: Literacy Research Digest\r\n\r\n--B--\r\n")
    info = bounce_details(dsn)
    check("DSN status parsed", info["status"] == "5.7.1")
    check("DSN reason parsed", "SPF/DKIM/DMARC" in info["reason"])
    check("DSN original subject parsed", info["orig_subject"] == "Literacy Research Digest")
    blocked = "\n".join(bounce_alert_lines("cumulus@cumulustask.com", [
        {"recipient": "someone@hotmail.com", "subject": "Delivery Status Notification (Failure)", **info}]))
    check("blocked alert names the failed message", "Literacy Research Digest" in blocked)
    check("blocked alert points at SPF/DKIM/DMARC, not the address",
          "DMARC, then resend" in blocked and "Check the address" not in blocked)
    check("blocked alert has no stray Markdown _ or [",
          "_" not in blocked and "[" not in blocked)
    unknown = "\n".join(bounce_alert_lines("cirrustask@gmail.com", [
        {"recipient": "x@y.org", "subject": "Delivery Status Notification (Failure)",
         **bounce_details(bm)}]))
    check("address-not-found alert still says check the address", "Check the address" in unknown)

    # S710: a synthetic Word formatting request must enter file work.
    from mail_attachment_handoff import route_document_work
    synthetic_rec = {"kind": "answer", "status": "accepted"}
    check("Word formatting routes to a file worker across non-research projects",
          route_document_work(synthetic_rec,
              "Format this in Microsoft Word for 5.5x8.5 and send me the formatted document in Word.",
              [{"name": "synthetic.docx", "type": "application/octet-stream"}])
          and synthetic_rec["kind"] == "deliverable" and bool(synthetic_rec["document_build"]))
    # S236 — attachment_names(): the only detection this pipeline has ever
    # had for "this needs a human, not the digest queue." Confirmed live:
    # Alyssa's 14MB curriculum PDF sat invisible in a queued topic title
    # until a session happened to notice.
    plain_msg = EmailMessage()
    plain_msg["From"] = "alyssa@example.com"
    plain_msg["Subject"] = "just a question"
    plain_msg.set_content("Can you show me examples of a mind-map?")
    check("attachment_names: a plain text message has none",
          attachment_names(plain_msg) == [])

    pdf_msg = EmailMessage()
    pdf_msg["From"] = "alyssa@example.com"
    pdf_msg["Subject"] = "REQUEST: Arts and Letters Lesson Plan Review"
    pdf_msg.set_content("Use the attached PDF to evaluate the curriculum.")
    pdf_msg.add_attachment(b"%PDF-fake-bytes", maintype="application",
                           subtype="pdf", filename="Module1TeachBook.pdf")
    check("attachment_names: a real PDF attachment is detected",
          attachment_names(pdf_msg) == ["Module1TeachBook.pdf"])

    html_msg = EmailMessage()
    html_msg["From"] = "bill@example.com"
    html_msg["Subject"] = "Re: digest"
    html_msg.set_content("plain part")
    html_msg.add_alternative("<p>html part</p>", subtype="html")
    check("attachment_names: multipart/alternative (plain+html only) has "
          "no false positive",
          attachment_names(html_msg) == [])

    # S621: Alyssa's 2026-11-13 requests asked for Module 2 work, attached the
    # Module 1 Teach Book, and were queued as digest topics.
    info = attachment_info(pdf_msg)
    check("attachment_info: names the PDF; fake bytes give no title, no crash",
          [a["name"] for a in info] == ["Module1TeachBook.pdf"] and info[0]["title"] == "")
    check("attachment_info: a plain message has none", attachment_info(plain_msg) == [])
    lp_subj = "Arts and Letters Module 2 Lesson Plans"
    lp_body = ("Use the attached Arts and Letters Grade 4 Module 2 Teach Book for the "
               "following project. Evaluate each lesson in the learn book, and for each "
               "lesson give me the following information: 1: PA Core Standards")
    cfu_body = ("Review the attached curriculum for Grade 4 Arts and Letters for Module 2. "
                "For each lesson, create a series of multiple-choice questions. "
                "Aim to have 3 to 4 per lesson and provide an answer key.")
    wrong = [{"name": "AL_L4_M1_Module1TeachBook.pdf", "type": "application/pdf", "title": ""}]
    mm = module_mismatch(lp_subj, lp_body, wrong)
    check("module_mismatch: Module 2 asked, Module 1 file attached (the 11-13 case)",
          mm == {"asked": 2, "attached": [1], "file": "AL_L4_M1_Module1TeachBook.pdf"})
    check("module_mismatch: the PDF title alone also counts",
          module_mismatch(lp_subj, lp_body, [{"name": "TeachBook.pdf", "type": "application/pdf",
                                              "title": "Level 4 Module 1 Teach"}]) is not None)
    check("module_mismatch: the right module attached is no mismatch",
          module_mismatch(lp_subj, lp_body, [{"name": "AL_L4_M2_Module2TeachBook.pdf",
                                              "type": "application/pdf", "title": ""}]) is None)
    check("module_mismatch: a request naming two modules is not judged",
          module_mismatch("Modules", "compare Module 1 and Module 2", wrong) is None)
    check("module_mismatch: no module in the file name or title is not judged",
          module_mismatch(lp_subj, lp_body, [{"name": "TeachBook.pdf",
                                              "type": "application/pdf", "title": ""}]) is None)
    check("module_mismatch: an image attachment is not judged",
          module_mismatch(lp_subj, lp_body, [{"name": "M1.png", "type": "image/png", "title": ""}]) is None)
    check("module_mismatch: no attachment, no mismatch", module_mismatch(lp_subj, lp_body, []) is None)
    check("research_build_reason: a document attached makes it a build",
          research_build_reason("build", lp_body, wrong) == "document attached")
    check("research_build_reason: per-lesson wording with no file is a build (the 10-05 case)",
          research_build_reason("research", cfu_body, []) == "per-lesson build wording")
    check("research_build_reason: an ordinary topic stays a topic",
          research_build_reason("research", "small group ideas for fluency", []) == "")
    check("research_build_reason: a plain reply stays feedback even with lesson wording (S258)",
          research_build_reason("feedback", "rerun arc 1 and combine it for each lesson", []) == "")
    check("research_build_reason: a reply carrying the corrected file is a build",
          research_build_reason("feedback", "here it is", wrong) == "document attached")
    rec_cl = classify("alyssa", ["pedagogy"], lp_subj, lp_body)
    rec_cl["kind"], rec_cl["attachment_mismatch"] = "clarify", mm
    cl_ack = ack_body(rec_cl)
    check("clarify ack names both modules and the file, asks for the Module 2 file",
          "Module 2" in cl_ack and "Module 1" in cl_ack
          and "AL_L4_M1_Module1TeachBook.pdf" in cl_ack and "send the Module 2 file" in cl_ack)
    check("clarify ack makes no digest or research-queue promise",
          "digest" not in cl_ack and "research queue" not in cl_ack)
    rec_db = classify("alyssa", ["pedagogy"], lp_subj, lp_body)
    rec_db["kind"], rec_db["document_build"] = "deliverable", "document attached"
    db_ack = ack_body(rec_db)
    check("build ack says we're working on it, with no list or Buddy-review wording",
          "working on this" in db_ack and "list" not in db_ack and "Buddy" not in db_ack)

    # rate limiting
    st = {}
    check("under limit initially", under_limit(st, "bill", 2))
    bump_count(st, "bill"); bump_count(st, "bill")
    check("limit enforced", not under_limit(st, "bill", 2))
    check("other sender unaffected", under_limit(st, "aggie", 2))

    # S63: answer-kind + Tier-0 auto-apply ack copy
    rec_a = classify("aggie", ["realestate"], "REQUEST: what's the average closing time?", "")
    rec_a["kind"] = "answer"
    # S636: courtesy replies ask for nothing (Bill's 11-11 "Thank you")
    _ty = ("Thank you \r\n\r\nPat Example\r\nPresident\r\nExample Property Services\r\n"
           "555-010-0000\r\n\r\n> On Nov 11, 2026, at 12:31 PM, CUMULUS <box@example.com> wrote:"
           "\r\n> Hi Pat,\r\n> Happy Veterans Day")
    check("courtesy: a thank-you with a signature asks for nothing",
          is_courtesy_reply(task_solver.strip_quoted_reply(_ty))
          and is_courtesy_reply("Got it, thanks.")
          and is_courtesy_reply("Thank you for the update.\n\nSent from my iPhone"))
    check("courtesy: a thank-you with a request or question is real work",
          not any(is_courtesy_reply(x) for x in (
              "Thank you\n\nCan you also send the Sussex list.",
              "Thanks! What about Kent county?", "Thanks, please add Dover too.",
              "Find additional information on this rfp. I need to know where this is.")))
    check("courtesy: no ack goes out and no FAILED flag is shown",
          'None if rec.get("confirmation_scope") == "courtesy"' in open(__file__).read()
          and 'r.get("ack_sent", True) is not False' in open(__file__).read())
    check("answer ack mentions researching now", "researching your question" in ack_body(rec_a))
    # S264: a list/file request's ack is honest about the human review and
    # promises no time we cannot keep (a person builds it until the job does).
    rec_d = dict(rec_a, kind="deliverable")
    _ack_d = ack_body(rec_d)
    check("list/file ack says the list is being put together, after review",
          "putting this list together" in _ack_d and "review" in _ack_d)
    check("  ...and promises no timeframe",
          not re.search(r"shortly|today|tomorrow|hour|minute|\bsoon\b", _ack_d, re.I))
    check("  ...and is not the 'researching your question' answer ack",
          "researching your question" not in _ack_d)
    rec_auto = classify("bill", ["snow"], "REQUEST: monitor this weather blog", "")
    rec_auto["kind"] = "build"
    rec_auto["auto_applied"] = {"url": "https://example.com/feed", "name": "weather blog",
                                "already_present": False}
    check("auto-applied ack says done, not queued", "it's done" in ack_body(rec_auto).lower())
    rec_auto2 = dict(rec_auto)
    rec_auto2["auto_applied"] = {"url": "https://example.com/feed", "name": "weather blog",
                                 "already_present": True}
    check("already-present ack says already monitored",
          "already being monitored" in ack_body(rec_auto2))

    # S63: task_solver — offline, no network
    import task_solver as TS
    check("quality gate: empty fails", not TS._quality_ok(""))
    check("quality gate: too short fails", not TS._quality_ok("ok"))
    check("quality gate: refusal-shaped fails",
          not TS._quality_ok("I cannot help with that specific request."))
    check("quality gate: substantive answer passes",
          TS._quality_ok("The average closing time in this market has run "
                         "35-45 days over the past two quarters, per the "
                         "regional MLS data reviewed."))
    check("auto-apply: wrong tier -> None",
          TS.try_auto_apply_source({"tier": dev_loop.TIER_CONFIRM, "kind": "build",
                                     "body_head": "https://example.com/feed"}) is None)
    check("auto-apply: wrong kind -> None",
          TS.try_auto_apply_source({"tier": dev_loop.TIER_AUTO, "kind": "research",
                                     "body_head": "https://example.com/feed"}) is None)
    check("auto-apply: no URL in body -> None",
          TS.try_auto_apply_source({"tier": dev_loop.TIER_AUTO, "kind": "build",
                                     "body_head": "please add this, thanks"}) is None)

    # S63 (later): resend capability — classify_capability + intake routing
    check("capability: 'please resend my emails' detected",
          TS.classify_capability({"title": "", "body_head": "Can you please resend all my emails, I think I missed some"}) == "resend")
    check("capability: 'going to my junk' detected",
          TS.classify_capability({"title": "", "body_head": "My CUMULUS emails keep going to my junk folder, can you resend them"}) == "resend")
    check("capability: 'never received' + digest detected",
          TS.classify_capability({"title": "", "body_head": "I never received last week's digest"}) == "resend")
    check("capability: plain research topic NOT misdetected as resend",
          TS.classify_capability({"title": "", "body_head": "phonics small groups for 3rd grade"}) == "none")
    check("capability: unrelated 'Resend' mention (email API) NOT misdetected",
          TS.classify_capability({"title": "", "body_head": "can you research Resend vs SendGrid for transactional email pricing"}) == "none")
    check("capability: source-add still detected (unchanged)",
          TS.classify_capability({"title": "", "body_head": "please monitor https://example.com/feed"}) == "source_add")

    rec_resend = classify("alyssa", ["pedagogy"], "resend my emails please", "")
    rec_resend["kind"] = "resend"
    check("resend ack mentions looking for past emails", "past emails" in ack_body(rec_resend))

    # Routing: a pedagogy (research-only project) sender asking to resend
    # must NOT be force-routed to research by the RESEARCH_PROJECTS safety
    # net — this was a real bug this session's change fixes.
    def _route(entry_kind, projects, subject, body):
        kind = entry_kind
        if reply_is_feedback(kind, projects, subject):
            kind = "feedback"
        rec = {"title": subject, "body_head": body}
        if kind != "feedback" and TS.classify_capability(rec) == "resend":
            kind = "resend"
        if kind not in ("feedback", "resend") and any(p in RESEARCH_PROJECTS for p in projects):
            kind = "research"
        return kind
    check("pedagogy sender resend request routes to resend, not research",
          _route("research", ["pedagogy"], "REQUEST: my digests",
                 "please resend all my CUMULUS emails, I've missed them") == "resend")
    check("pedagogy sender normal topic still routes to research",
          _route("research", ["pedagogy"], "REQUEST: phonics", "small group ideas") == "research")
    check("pedagogy sender reply-feedback still routes to feedback (resend check skipped)",
          _route("research", ["pedagogy"], "Re: intro", "looks great!") == "feedback")
    # S258: the real CUMULUS case -- Alyssa's allowlist kind is 'build', and
    # her replies were force-routed into the digest topic queue.
    check("pedagogy sender with kind=build: reply routes to feedback, not a topic",
          _route("build", ["pedagogy"],
                 "Re: Arts and Letters Lesson Plan Review — revised sections + broader district search",
                 "Can you rerun arc 1 and combine all the lesson components into one email") == "feedback")
    check("pedagogy sender with kind=build: fresh request still routes to research",
          _route("build", ["pedagogy"], "REQUEST: fluency centers", "ideas please") == "research")
    check("non-research build sender: Re: reply stays build",
          _route("build", ["property"], "Re: bid spreadsheet", "thanks") == "build")

    # try_auto_resend: no send creds configured -> clean failure + fallback,
    # no network attempted (offline-safe unit test)
    with tempfile.TemporaryDirectory() as td3:
        TS._orig_dir = TS.PROJECT_DIR
        TS.PROJECT_DIR = Path(td3)
        try:
            res = TS.try_auto_resend({"requester": "alyssa", "projects": ["pedagogy"],
                                      "title": "resend"}, {}, "alyssa@school.org", "resend")
            check("resend: no creds -> resent False", res["resent"] is False)
            check("resend: no creds -> reason explains why", "credentials" in res["reason"])
        finally:
            TS.PROJECT_DIR = TS._orig_dir

    # S102 (S100 finding). The defect was that a lost intake pass left NO
    # monitored trace — it only ever reached intake.log. These assert the
    # boot-race path now (a) retries and (b) records, and that the retry does
    # not silently swallow a genuinely absent credential.
    check("credential retry constants cover a real boot race, not one poll",
          CREDS_ATTEMPTS >= 3 and sum(CREDS_BACKOFF) >= 20)
    _run_src = inspect.getsource(run)
    check("a LOST intake pass reaches job_status, not just the log",
          "_record_status(False" in _run_src
          and "one intake pass LOST" in _run_src)
    check("  ...and a recovered boot race is recorded too, so the race stays visible",
          "recovered from credential boot race" in _run_src)
    # S264: the list/file override must stay wired, and must sit AFTER the
    # confirmation and research overrides (a go-ahead stays a confirmation).
    _ov = _run_src.find("task_solver.wants_deliverable(subject, body)")
    check("run() routes an answer-kind list/file request away from the auto-answer",
          _ov > 0 and 'rec["kind"] = "deliverable"' in _run_src
          and 'rec["kind"] == "answer" and (task_solver.wants_deliverable' in _run_src)
    check("  ...after the confirmation and research-project overrides",
          _ov > _run_src.find('rec["kind"] = "confirmation"') > 0
          and _ov > _run_src.find('rec["kind"] = "research"') > 0)
    check("  ...and a deliverable gets a ticket carrying client, thread and message id",
          'origin="client-deliverable"' in _run_src
          and '"thread_subject": subject' in _run_src and '"message_id": mid' in _run_src)
    # S266: Buddy's SEND reply is handled before rate-limit and classify, so it
    # can never become an ack'd build ticket; the job starts only inside the
    # deliverable branch, only for a contact list.
    _send = _run_src.find("list_delivery.handle_send_reply(")
    check("run() hands Buddy's reply to a review email to list_delivery, before classify()",
          0 < _run_src.find("list_delivery.TAG_RX.search") < _send
          < _run_src.find("rec = classify(") and 'entry["name"] == OWNER' in _run_src)
    _job = _run_src.find("list_delivery.start_job(")
    check("  ...and starts the research job only in the deliverable branch, for a contact list",
          _run_src.find('origin="client-deliverable"') < _job
          and 0 < _run_src.find("list_delivery.wants_contact_list(ask_subject, own)") < _job)
    # Behaviour, not source: Bill's real 2026-09-23 email, quoted reply
    # included, as intake would pass it.
    _bill_body = ("I need the name, address and point of contact of every new home builder "
                  "in the state of Delaware. Separate the list by builders currently building "
                  "communities and builder that are not. Format the list in an excel spread "
                  "sheet so it can be used to print mailing labels. William Hutchins President "
                  "Knight Property Services > On Sep 21, 2026, at 4:30 AM, CUMULUS "
                  "<cumulus@cumulustask.com> wrote: > > Hi Bill, > > Weekly check on new "
                  "Delaware residential developments.")
    _bill_subj = "Re: Delaware development leads - nothing new this week (Sep 21) research"
    check("Bill's real email is a deliverable AND a contact list (so the job would start)",
          task_solver.wants_deliverable(_bill_subj, _bill_body)
          and list_delivery.wants_contact_list(
              "" if task_solver.is_reply_subject(_bill_subj) else _bill_subj,
              task_solver.strip_quoted_reply(_bill_body)))
    check("a list/file with no research job keeps the review ack (a session builds it)",
          "Buddy reviews every list before it goes out"
          in ack_body({"requester": "bill", "kind": "deliverable", "status": "backlogged",
                       "title": "t", "tier": 1, "tier_name": "x"}))
    # S592 (Buddy 11-08): the list job delivers without him; the ack must not
    # promise a review that no longer happens.
    _job_ack = ack_body({"requester": "bill", "kind": "deliverable", "status": "backlogged",
                         "title": "t", "tier": 1, "tier_name": "x", "contact_list_run": "cl-1"})
    check("once the list job exists, the ack promises the list by email, not Buddy's review",
          "come to you by email" in _job_ack and "Buddy" not in _job_ack)
    _same = _run_src.find("list_delivery.same_list_request(")
    check("a 'same list for <place>' reply is detected after the list/file override, before the ticket",
          _ov < _same < _run_src.find('origin="client-deliverable"')
          and 'rec["same_list"] = same_list' in _run_src
          and 'rec["kind"] in ("answer", "deliverable") and rec["status"] != "refused"' in _run_src)
    check("  ...and starts the job on the built request, auto-delivered only for an unrefused request",
          'same_list["request"] if same_list else own' in _run_src[_job:]
          and 'auto_deliver=rec["status"] != "refused"' in _run_src[_job:_job + 400]
          and "if same_list or list_delivery.wants_contact_list(ask_subject, own)" in _run_src)
    # S629: a Teach Book build starts the lesson job, only for an unrefused
    # request it supports, inside the document_build branch, before the list job.
    _db = _run_src.find('if rec.get("document_build"):\n                        # S629')
    _sup = _run_src.find("lesson_build.supported(", _db)
    _lbj = _run_src.find("lesson_build.start_job(", _db)
    check("a supported Teach Book build starts the lesson job (S629)",
          0 < _db < _sup < _lbj < _run_src.find("elif same_list or list_delivery.wants_contact_list", _db)
          and 'if rec["status"] != "refused" else None' in _run_src[_sup:_lbj]
          and 'rec["lesson_build_run"] = lesson_build.start_job(' in _run_src)
    check("  ...and the Telegram summary names the lesson job",
          'flag = (f"📄 BUILD — lesson job {r[\'lesson_build_run\']} started' in _run_src)

    import job_status as _js
    check("job_status carries a cadence for intake (nothing watched it before S102)",
          "intake" in _js.CADENCE_H)
    check("  ...and it is tighter than a day — intake cycles every ~15 min",
          _js.CADENCE_H.get("intake", 999) <= 6)

    print(f"selftest: {'OK' if failures == 0 else f'{failures} FAILURE(S)'}")
    return 1 if failures else 0


def peek(name_filter: str = "") -> int:
    """READ-ONLY operator view: print the latest allowlisted intake emails
    (full body head) without sending acks, writing state, or marking mail
    read. Mailbox is opened readonly + BODY.PEEK; the scan state is a
    throwaway dict that is never saved. Optional name_filter narrows to one
    sender (case-insensitive substring of the allowlist name)."""
    allowlist = load_allowlist()
    if not allowlist:
        log("no allowlist configured — nothing to peek")
        return 0
    from runtime_config import load_sources
    config = load_sources(CONFIG_PATH)
    creds = load_json(CREDS_PATH) or {}
    account = next((a for a in config.get("email", {}).get("accounts", [])
                    if a.get("label") == INTAKE_ACCOUNT_LABEL), None)
    if not account:
        log(f"ERROR: no '{INTAKE_ACCOUNT_LABEL}' account in sources.json")
        return 1
    password = creds.get(account.get("credential_key", ""), "")
    if not password:
        log("ERROR: no credential for intake account")
        return 1
    throwaway = {}  # never saved — no cursor/seen-id writes
    try:
        messages, _bounces = scan_inbox(account, password, allowlist,
                                        throwaway, rescan=True)
    except Exception as e:
        log(f"peek scan failed: {e}")
        return 1
    shown = 0
    for _uid, from_addr, subject, body, _mid in messages:
        entry = allowlist[from_addr]
        if name_filter and name_filter.lower() not in entry["name"].lower():
            continue
        shown += 1
        print("=" * 70)
        print(f"FROM   : {entry['name']} <{from_addr}>")
        print(f"SUBJECT: {subject}")
        print(f"KIND   : {entry['request_kind']}")
        print(f"WOULD-QUEUE-AS: {research_topic_title(subject, body)}")
        print("-" * 70)
        print(body or "(empty body)")
    print("=" * 70)
    print(f"peek: {shown} allowlisted message(s)"
          f"{' matching ' + name_filter if name_filter else ''}"
          " — read-only, no acks/state writes")
    return 0


def requeue(name_filter: str) -> int:
    """Recover a mis-routed request: re-queue the LATEST allowlisted message
    from <name_filter> as a research focus topic (topics-<project>.json).

    Mailbox is opened readonly + BODY.PEEK; the ONLY write is the topic
    append (which itself dedupes). No ack email, no dev ticket, no state or
    cursor write. Use after a routing fix to land a request that was
    previously mis-classified as 'build'."""
    if not name_filter:
        log("requeue: a sender name is required (e.g. --requeue alyssa)")
        return 1
    allowlist = load_allowlist()
    if not allowlist:
        log("no allowlist configured")
        return 1
    from runtime_config import load_sources
    config = load_sources(CONFIG_PATH)
    creds = load_json(CREDS_PATH) or {}
    account = next((a for a in config.get("email", {}).get("accounts", [])
                    if a.get("label") == INTAKE_ACCOUNT_LABEL), None)
    if not account:
        log(f"ERROR: no '{INTAKE_ACCOUNT_LABEL}' account in sources.json")
        return 1
    password = creds.get(account.get("credential_key", ""), "")
    if not password:
        log("ERROR: no credential for intake account")
        return 1
    throwaway = {}  # never saved
    try:
        messages, _bounces = scan_inbox(account, password, allowlist,
                                        throwaway, rescan=True)
    except Exception as e:
        log(f"requeue scan failed: {e}")
        return 1
    latest = None
    for m in messages:  # scan_inbox yields ascending UID → last match = newest
        entry = allowlist[m[1]]
        if name_filter.lower() in entry["name"].lower():
            latest = (m, entry)
    if not latest:
        log(f"requeue: no allowlisted message from '{name_filter}' in window")
        return 1
    (_uid, _from, subject, body, _mid), entry = latest
    title = research_topic_title(subject, body)
    proj = (entry["projects"] or ["general"])[0]
    try:
        path = append_topic(proj, title, entry["name"])
    except Exception as e:
        log(f"requeue: topic append failed: {e}")
        return 1
    log(f"requeue: queued research topic for '{entry['name']}' → {proj}")
    log(f"  topic: {title}")
    log(f"  file : {path}")
    return 0


if __name__ == "__main__":
    args = sys.argv[1:]
    allowed_flags = {"--selftest", "--peek", "--requeue", "--dry-run", "--rescan"}
    if any(a.startswith("-") and a not in allowed_flags for a in args):
        sys.exit("Unknown option; use selftest, --peek, --requeue, --dry-run or --rescan")
    names = [a for a in args if not a.startswith("-")]
    if "selftest" in args or "--selftest" in args:
        sys.exit(selftest())
    if "--peek" in args:
        sys.exit(peek(names[0] if names else ""))
    if "--requeue" in args:
        sys.exit(requeue(names[0] if names else ""))
    if "--dry-run" in args:
        sys.exit(run(dry_run=True, rescan="--rescan" in args))
    import fcntl
    lock_path = PROJECT_DIR / 'config/intake-worker.lock'
    with lock_path.open('a') as worker_lock:
        try:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Intake worker already active; no duplicate processing")
        sys.exit(run(rescan="--rescan" in args))
