#!/usr/bin/env python3
"""
dev_loop.py — CIRRUS Autonomous Dev-Loop, Phase 1 core.

This is the machinery that turns a free-text self-review proposal (the /approve
queue) into something CIRRUS can eventually build, test, and deploy on its own
with minimal interaction. Phase 1 delivers the three foundations that make that
safe; it does NOT yet auto-write code (that is Phase 2). What it provides today:

  1. STRUCTURED PROPOSAL SPEC  — make_spec(): attaches a machine-actionable
     {id, tier, files_to_change, test_plan, rollback, ...} block to each
     proposal so a future dev agent has an unambiguous spec to work against.
  2. RISK CLASSIFIER           — classify_risk(): maps a proposal to a risk tier
     (0 auto / 1 one-tap confirm / 2 design-first / never-auto) and, critically,
     hard-blocks the never-auto categories (credentials, deletion, financial,
     access-control, irreversible) no matter how a proposal is phrased.
  3. SELF-CHANGES LEDGER       — ledger_append(): append-only audit trail
     (JSONL + human-readable markdown) of everything the loop proposes or does,
     so nothing autonomous is ever unaccountable.

Pure logic + local file I/O only — no network, no LLM — so it is unit-testable
anywhere (see the __main__ self-test) and cheap to reason about. cirrus_daily's
--dry-run path is the test harness these specs point at.

See docs/CIRRUS-Autonomous-Dev-Loop.md for the architecture.
"""

import contextlib
import fcntl
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

# Which environment this box promotes changes to. Dev-loop auto-applies land here.
# CIRRUS today = "cirrus-dev"; when CUMULUS is racked, set CIRRUS_TARGET_ENV=
# "cumulus-beta" so the loop auto-deploys to beta instead of prod. Config flip,
# not a rewrite. See docs/CIRRUS-CUMULUS-Environment-Plan.md.
TARGET_ENV = os.environ.get("CIRRUS_TARGET_ENV", "cirrus-dev")

# ── Risk tiers ────────────────────────────────────────────────────────────────
TIER_AUTO   = 0   # reversible + additive + non-critical → may auto-apply
TIER_CONFIRM = 1  # code change, dry-run-validatable, git-revertible → one tap
TIER_DESIGN = 2   # behavioural/schema/critical-path change → design first
TIER_NEVER  = -1  # must never be automated — human does it by hand

TIER_NAME = {
    TIER_AUTO: "Tier 0 (auto)",
    TIER_CONFIRM: "Tier 1 (one-tap confirm)",
    TIER_DESIGN: "Tier 2 (design-first)",
    TIER_NEVER: "NEVER-auto (human only)",
}

# Anything matching these is forced to NEVER-auto, regardless of type/phrasing.
# Ordered by concern; the first hit wins and is reported as the reason.
_NEVER_PATTERNS = [
    ("credential/secret",   r'\b(password|passwd|credential|secret|api[\s_-]?key|'
                            r'token|oauth|ssh\s*key|private\s*key|\.env\b)\b'),
    # S264: bare "format" refused Bill's builder-list request ("Format the list
    # in an excel spread sheet") as destructive. Only formatting STORAGE is.
    ("deletion/destruction", r'\b(delete|rm\s+-rf|drop\s+table|truncate|wipe|'
                             r'purge|hard[\s-]?delete|empty\s+trash|'
                             r'format\s+(the\s+|a\s+|my\s+|this\s+)?(disk|drive|'
                             r'hard\s*drive|volume|partition|ssd|usb|sd\s*card|'
                             r'file\s*system))\b'),
    ("financial",           r'\b(payment|invoice|charge|purchase|buy|sell|trade|'
                            r'transfer\s+funds|wire|crypto|bank|credit\s*card)\b'),
    ("access-control",      r'\b(permission|chmod|chown|sudo|access\s*control|'
                            r'sharing|acl|grant\s+access|make\s+public)\b'),
    ("auth/send path",      r'\b(smtp\s+password|login\s+credential|reset\s+password|'
                            r'2fa|mfa|recovery\s+(email|contact))\b'),
]

# read_only=True (mail from intake's allowlisted clients): a
# deletion, financial or access-control word refuses only when the request
# ALSO asks us to do that thing. "Which banks finance HOAs" or "who is in charge
# of the HOA" names a thing; "please pay the invoice" asks for an act. These
# ADD a condition to the patterns above and never trigger alone, so read-only
# refuses a subset of what the full gate refuses. Credential and auth/send
# patterns are not listed here, so they refuse on the word itself for every kind.
_ASKED = (r"\b(?:please|pls|kindly|go\s+ahead\s+and|(?:can|could|would|will)\s+you"
          r"|i\s+(?:need|want)\s+you\s+to|i['’]?d\s+like\s+you\s+to|you\s+should)\s+")
# Sentence start (or right after a greeting), and not a sentence ending in '?':
# "Charge per push or per season?" is a question, "Charge my card." is not.
_OPENS = (r"(?:^|[.!?;:]\s+|^(?:hi|hello|hey|dear|good\s+(?:morning|afternoon|evening))"
          r"\b[^,.!]{0,30}[,.!]\s+)")


def _act(verbs: str) -> str:
    return rf"(?:{_ASKED}(?:{verbs})\b|{_OPENS}(?:{verbs})\b(?![^.!?]*\?))"


_ACTION_NEVER_PATTERNS = {
    "deletion/destruction": _act(r"delete|erase|wipe|purge|destroy|truncate") +
        r"|\b(rm\s+-rf|drop\s+table|hard[\s-]?delete|empty\s+trash)\b"
        r"|\bformat\s+(the\s+|a\s+|my\s+|this\s+)?(disk|drive|hard\s*drive|volume|"
        r"partition|ssd|usb|sd\s*card|file\s*system)\b",
    "financial": _act(r"pay|buy|purchase|sell|trade|wire|transfer|charge|refund|invest") +
        r"|\b(transfer\s+funds|wire\s+transfer|routing\s+number|cvv|"
        r"(credit|debit)\s*card\s+(number|details|info))\b",
    "access-control": _act(r"grant|revoke|share\s+(?:\S+\s+){0,4}?with|"
                           r"give\s+(?:\S+\s+){0,3}?(?:access|permission)|"
                           r"make\s+(?:\S+\s+){0,3}?public(?!\s+records?)") +
        r"|\b(chmod|chown|sudo)\b",
}


def _asks_us_to_act(label: str, detail: str, source_line: str) -> bool:
    rx = _ACTION_NEVER_PATTERNS[label]
    return any(re.search(rx, part, re.IGNORECASE) for part in (detail, source_line))


# Tier 2 (design-first): touches a critical/irreversible-ish path even though it
# isn't a hard NEVER. These are code changes we want a human design pass on.
_DESIGN_PATTERNS = [
    ("email/send path",  r'\b(send_digest|send_email|smtp|outgoing\s+email|'
                         r'email\s+delivery)\b'),
    ("schema/data model", r'\b(schema|migrat|database|sqlite|data\s+model|'
                          r'rewrite|refactor\s+core)\b'),
    ("service lifecycle", r'\b(launchctl|restart\s+service|kickstart|daemon|'
                          r'cron|launchagent|deploy\s+pipeline)\b'),
    ("model swap",       r'\b(replace\s+model|swap\s+model|change\s+the\s+model|'
                         r'default\s+model)\b'),
]

# Tier 0 (auto): additive, reversible, already the established auto-boundary.
_AUTO_PATTERNS = [
    ("add monitoring source", r'\b(add|subscribe|follow|monitor|track)\b[^.]*?'
                              r'\b(rss|feed|podcast|newsletter|blog|substack|source)\b'),
]

# Hardware / environment asks — Buddy provisions these; not a code task at all.
_HARDWARE_RX = re.compile(
    r'\b(gpu|vram|unified\s+memory|\bdgx\b|spark|mac\s+studio|rtx|blackwell|'
    r'\bm5\b|dedicated\s+(server|machine|box|rig)|hardware)\b', re.IGNORECASE)

# Map the self-review item "type" to a baseline tier before keyword overrides.
_TYPE_BASELINE = {
    "ADD_SOURCE":         TIER_AUTO,
    "PULL_MODEL":         TIER_CONFIRM,   # reversible, but resource-heavy
    "CAPABILITY_REQUEST": TIER_CONFIRM,   # e.g. `pip install x` — unless hardware
    "CIRRUS_NOTE":        TIER_CONFIRM,   # a suggested enhancement
}

_URL_RX = re.compile(r'https?://[^\s`\'")\]]+')


def classify_risk(ptype: str, detail: str, source_line: str = "",
                  read_only: bool = False):
    """Return (tier:int, reason:str). NEVER patterns always win, then hardware,
    then Tier-2 design patterns, then Tier-0 auto patterns, else the type
    baseline (defaulting to Tier 1 — a human-confirmed code change).
    read_only: see _ACTION_NEVER_PATTERNS."""
    blob = f"{detail} {source_line}".lower()

    for label, rx in _NEVER_PATTERNS:
        if re.search(rx, blob, re.IGNORECASE):
            if (read_only and label in _ACTION_NEVER_PATTERNS
                    and not _asks_us_to_act(label, detail, source_line)):
                continue
            return TIER_NEVER, f"matches never-auto category: {label}"

    if ptype == "CAPABILITY_REQUEST" and _HARDWARE_RX.search(blob):
        return TIER_NEVER, "hardware/environment provisioning (human only)"

    for label, rx in _DESIGN_PATTERNS:
        if re.search(rx, blob, re.IGNORECASE):
            return TIER_DESIGN, f"touches critical path: {label}"

    for label, rx in _AUTO_PATTERNS:
        if re.search(rx, blob, re.IGNORECASE):
            return TIER_AUTO, f"additive & reversible: {label}"

    baseline = _TYPE_BASELINE.get(ptype, TIER_CONFIRM)
    return baseline, f"type baseline for {ptype or 'unknown'}"


def _guess_files(ptype: str, detail: str):
    """Best-effort guess of which files a proposal would touch — a hint for the
    (future) dev agent, not a contract. Conservative: empty when unsure.

    S233: 'monitor'/'track'/'watch'/'alert' added to the source-ish group, and
    a new install/package/dependency group, both mapping to config/sources.json
    -- not because that file is where a new dependency belongs (it never is;
    rule 5 forbids new deps outright), but because ANY non-empty guess here is
    what lets the request reach the builder at all instead of being refused
    pre-model with a generic "no files_to_change" message. The builder already
    gives the clear, correct answer ("this needs a new dependency, which this
    architecture forbids") when it gets that far -- prop-2026-09-12-1 (Reducto)
    proves it, because "model" already routed it to config/sources.json. Two
    proposals with the exact same shape of ask -- prop-2026-07-29-1 ("add
    monitoring for AI policy updates") and prop-2026-08-30-1 ("install Python
    package requests-html") -- matched NONE of the old patterns, got an empty
    files_to_change, and were refused before ever reaching the builder for that
    same clear answer. A guess that is technically "wrong" but still reaches
    the builder beats a correct-looking empty list that dead-ends the request
    before anyone -- human or model -- explains why."""
    b = detail.lower()
    files = []
    if (ptype == "ADD_SOURCE"
            or re.search(r'\b(rss|feed|source)\b', b)
            or re.search(r'monitor|track|watch|alert', b)):
        files.append("config/sources.local.json")
    if re.search(r'\bdigest|summar|dedupe|article\b', b):
        files.append("cirrus_daily.py")
    if re.search(r'\baction\s+item|extract\b', b):
        files.append("extract_actions.py")
    if re.search(r'\bemail|send\b', b):
        files.append("send_digest.py")
    if re.search(r'\btelegram|bot|/approve|command\b', b):
        files.append("cirrus_bot.py")
    # A comparison in digest prose does not change the model configuration.
    digest_comparison = ("cirrus_daily.py" in files and "prompt" in b
                         and re.search(r'\bcloud vs\.? local models?\b', b)
                         and not re.search(r'\b(install|configure|switch|pull|qwen|ollama)\b', b))
    if not digest_comparison and re.search(r'\bmodel|qwen|ollama|pull\b', b):
        files.append("config/sources.json")
    if re.search(r'install.*(package|library|dependency)|pip install|\bpypi\b', b):
        files.append("config/sources.json")
    return sorted(set(files))


def make_spec(item: dict, idx: int, date: str = None):
    """Attach a machine-actionable spec to a self-review proposal.

    item: {type, detail, source_line?}  →  returns the dev_spec dict.
    The spec is additive metadata; existing /approve consumers ignore it."""
    date = date or datetime.now().strftime("%Y-%m-%d")
    ptype = item.get("type", "")
    detail = item.get("detail", "")
    source_line = item.get("source_line", "")
    tier, reason = classify_risk(ptype, detail, source_line)

    # Default test plan is the dry-run harness; NEVER/hardware items are not built.
    if tier == TIER_NEVER:
        test_plan = "n/a — human-only; do not automate"
        rollback = "n/a"
    elif tier == TIER_AUTO:
        test_plan = "validate source URL resolves; already reversible (overlay)"
        rollback = "remove entry from config/sources.local.json (outside git)"
    else:
        test_plan = ("py_compile changed files → runner daily-dryrun → review "
                     "DRYRUN-daily-*.md for regressions before live deploy")
        rollback = "git revert <sha> in cirrus-repo → deploy (job none)"

    return {
        "id": f"prop-{date}-{idx}",
        "type": ptype,
        "tier": tier,
        "tier_name": TIER_NAME[tier],
        "tier_reason": reason,
        "files_to_change": _guess_files(ptype, detail),
        "test_plan": test_plan,
        "rollback": rollback,
        "auto_eligible": tier in (TIER_AUTO, TIER_CONFIRM),
        "created": date,
        "status": "proposed",
    }


# ── Self-changes ledger ───────────────────────────────────────────────────────
def _ledger_paths(project_dir):
    base = Path(project_dir) / "logs" / "self-changes"
    base.mkdir(parents=True, exist_ok=True)
    return base / "ledger.jsonl", base / "CHANGES.md"


def ledger_append(entry: dict, project_dir):
    """Append one event to the append-only self-changes ledger (JSONL) and
    mirror a human-readable line into CHANGES.md. Every autonomous action —
    proposal, build, test, deploy, rollback — should leave a row here.

    entry should include at least: {event, id, tier_name?, detail?, result?}.
    Returns the JSONL path written."""
    jsonl, md = _ledger_paths(project_dir)
    row = dict(entry)
    row.setdefault("ts", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    with open(jsonl, "a") as f:
        f.write(json.dumps(row) + "\n")

    if not md.exists():
        md.write_text("# CIRRUS self-changes ledger\n\n"
                      "Append-only audit trail of the Autonomous Dev-Loop. "
                      "Newest at the bottom.\n\n"
                      "| when | event | id | tier | detail | result |\n"
                      "|------|-------|----|------|--------|--------|\n")
    detail = str(row.get("detail", ""))[:80].replace("|", "/").replace("\n", " ")
    result = str(row.get("result", ""))[:40].replace("|", "/").replace("\n", " ")
    with open(md, "a") as f:
        f.write(f"| {row['ts']} | {row.get('event','')} | {row.get('id','')} "
                f"| {row.get('tier_name','')} | {detail} | {result} |\n")
    return jsonl


# ── Ticket queue (end-user direct intake P2 — see docs/END-USER-DIRECT-INTAKE.md)
# Separate file from build-queue.jsonl ON PURPOSE: dev_agent does not read
# tickets yet. Wiring tickets into the nightly sweep (with per-project patch
# scopes) is the next P2 step, after the first live Tier-1 build is verified.

def _ticket_path(project_dir):
    base = Path(project_dir) / "logs" / "dev-loop"
    base.mkdir(parents=True, exist_ok=True)
    return base / "ticket-queue.jsonl"


# S497 P9 (Buddy, 2026-10-26): these exact messages are POLICY holds that our own
# routing/qualification/budget code raises on purpose -- an approval under review, a
# lapsed qualification, a spend cap. They are not code defects, so a repair ticket
# built from one sends the dev-agent to "fix" a deliberate hold: Skywarden's
# alopecia-brief tickets failed as cannot-build on 10-23 and 10-25. Such a ticket
# goes to a Cowork session (status 'session'), never the unattended build queue.
# Exact phrases only (each verified to exist in the raising code), so a real bug
# that merely mentions approvals is still built.
POLICY_HOLD_MARKERS = (
    "foundation route requires review or deferral",          # ensemble.py
    "capability selection unavailable or requirements unmet",  # capability_dispatch.py
    "foundation contract changed; review required",          # capability_registry.py
    "no validated model meets requirements",                 # capability_selection.py
    "qualification expired",                                 # fleet_queue / fleet_controller
    "aggregate budget denied",                               # ensemble.py
    "route budget exhausted",                                # ensemble.py
    "project reviewer limit exceeded",                       # ensemble.py
)


def policy_hold(text: str):
    """The first policy-hold marker in `text`, or None."""
    low = (text or "").lower()
    return next((m for m in POLICY_HOLD_MARKERS if m in low), None)


def ticket_create(requester: str, projects, title: str, detail: str = "",
                  origin: str = "ticket", project_dir=None, meta: dict = None,
                  session_reason: str = ""):
    """Classify + append one end-user ticket. Returns the ticket dict.
    status: queued (Tier 0/1), session (Tier 2 — needs a working session),
    refused (NEVER pattern). S814: only a queued "skywarden-repair" ticket is built
    unattended (dev_agent.promote_tickets, on purpose). A queued ticket from
    Buddy or a client is picked up by nobody; Telewarden lists it after a day.
    session_reason (S814): why a Tier 0/1 request needs a session, not the queue.
    meta (S264): stored as-is under "meta" for a later handler to read back
    (client key, thread subject, message id); never classified."""
    detail = (detail or title or "").strip()
    title = (title or detail or "(untitled)").strip()
    tier, reason = classify_risk("USER_REQUEST", detail, title)
    spec = make_spec({"type": "USER_REQUEST", "detail": detail,
                      "source_line": title},
                     idx=int(datetime.now().strftime("%H%M%S")))
    if tier == TIER_NEVER:
        status = "refused"
    elif tier >= TIER_DESIGN:
        status = "session"
    else:
        status = "queued"
    hold = policy_hold(detail + "\n" + title)
    if status == "queued" and hold:
        status = "session"
        reason = ("policy hold, not a code defect (%s): Cowork review, not the build queue; "
                  % hold) + reason
    for_session = status == "queued" and bool(session_reason)
    if for_session:
        status = "session"
        reason = session_reason + "; " + reason
    ticket = {
        "id": f"ticket-{datetime.now().strftime('%Y%m%d-%H%M%S')}",
        "created": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "origin": origin,
        "requester": str(requester)[:40],
        "projects": list(projects or []),
        "title": title[:200],
        "detail": detail[:1000],
        "tier": tier,
        "tier_name": TIER_NAME[tier],
        "tier_reason": reason,
        "dev_spec": spec,
        "status": status,
    }
    if meta:
        ticket["meta"] = dict(meta)
    pd = Path(project_dir) if project_dir else Path.home() / "projects/cirrus-digest"
    with _ticket_lock(pd):
        existing = ticket_load(pd)
        # S539: ids are per-second, and closing a ticket by id would also close
        # a second one filed in the same second (one intake poll, two emails).
        ids, base, n = {t.get("id") for t in existing}, ticket["id"], 1
        while ticket["id"] in ids:
            n += 1
            ticket["id"] = f"{base}-{n}"
        if origin == "skywarden-repair":
            # S539: one open ticket per unit. The filer's own reuse window was
            # 24h, so a unit failing daily opened a new ticket daily
            # (alopecia-agent: seven between 10-01 and 10-25). A repeat now
            # counts against the open ticket; the original was already notified.
            same = [t for t in existing if t.get("origin") == origin
                    and t.get("title") == ticket["title"]
                    and t.get("status") in OPEN_TICKET_STATES]
            if same:
                return _ticket_rewrite(pd, lambda t: t.get("id") == same[-1]["id"], {
                    "repeats": int(same[-1].get("repeats") or 0) + 1,
                    "last_seen": ticket["created"]})[-1]
        with open(_ticket_path(pd), "a") as f:
            f.write(json.dumps(ticket) + "\n")
    ledger_append({"event": "ticket", "id": ticket["id"],
                   "tier_name": ticket["tier_name"],
                   "detail": f"{requester}: {title}", "result": status}, pd)

    # S74 (Buddy): "if it requires help then it would defer to us getting
    # together." It was deferring — silently. A ticket that needs a human was
    # written to a file and nobody was told, so a client question we could not
    # answer waited until somebody happened to look.
    #
    # Only 'session' and 'refused' notify. A 'queued' repair ticket is built by
    # the dev agent unattended; one from a person is not, and Telewarden lists
    # it once it is a day old (S814). A session_reason ticket is offered to
    # Telewarden first, which counts it in the morning brief.
    if status in ("session", "refused"):
        try:
            _notify_ticket(requester, title, status, ticket.get("id", ""), pd,
                           **({"offer": True} if for_session else {}))
        except Exception:
            pass          # never let a notification failure lose the ticket
    return ticket


try:
    from telegram_outbox import record as _outbox, hold as _hold
except ImportError:  # not deployed beside this copy: send exactly as before
    def _outbox(*_a):
        pass

    def _hold(*_a):
        return False


def _notify_ticket(requester, title, status, tid, pd, offer=False):
    """Telegram, best-effort. Bot token goes in the POST body, never the URL —
    a URL is argv and that is how a token leaked on 2026-08-22 (T21).
    offer (S814): hand it to Telewarden first; sent as before if not taken."""
    import urllib.parse, urllib.request
    creds = json.loads((Path(pd) / "config" / "credentials.json").read_text())
    tok, chat = creds.get("telegram_bot_token"), creds.get("telegram_user_id")
    if not tok or not chat:
        return
    what = ("needs a working session" if status == "session"
            else "was REFUSED by the risk gate")
    msg = (f"\U0001F3AB Ticket {tid} {what}\n"
           f"from: {requester}\n{title[:180]}\n\n"
           f"Nothing is blocked on the client's side \u2014 they got a reply. "
           f"This is the part that needs you.")
    if offer and _hold(msg, tok):
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(
            f"https://api.telegram.org/bot{tok}/sendMessage", data=data), timeout=20)
    except Exception:
        _outbox(msg, False, tok)
        raise
    _outbox(msg, True, tok)


# S539: until now nothing closed a ticket, so "queued" said nothing about
# whether a request was open (CIRRUS: 12 queued, July Bill work among them).
OPEN_TICKET_STATES = ("queued", "session")
CLOSED_TICKET_STATES = ("resolved", "superseded")


@contextlib.contextmanager
def _ticket_lock(pd):
    """Every write to the queue holds this. A rewrite racing an append would
    drop the appended ticket. Read-only open: the root-run Skywarden filer may
    have created the lock file, and flock needs no write access."""
    fd = os.open(str(_ticket_path(pd)) + ".lock", os.O_RDONLY | os.O_CREAT, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _ticket_rewrite(pd, match, fields):
    """Merge `fields` (a dict, or a function of the ticket returning one) into
    every ticket `match` accepts, in file order; return those tickets.
    Caller holds _ticket_lock. Atomic replace keeping the old owner and mode:
    the Skywarden filer runs as root, and a root-owned 0644 queue would lock
    buddy out of it on CUMULUS (and widen it from 0600)."""
    tf = _ticket_path(pd)
    st = tf.stat()
    out, hits = [], []
    for line in tf.read_text().splitlines():
        try:
            t = json.loads(line)
        except Exception:
            out.append(line)
            continue
        if match(t):
            t.update(fields(t) if callable(fields) else fields)
            hits.append(t)
            line = json.dumps(t)
        out.append(line)
    if not hits:
        return hits
    fd, tmp = tempfile.mkstemp(dir=str(tf.parent), prefix=tf.name + ".")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(out) + "\n")
        os.chmod(tmp, st.st_mode & 0o777)
        if os.geteuid() == 0:
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, tf)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return hits


def ticket_update(ticket_id: str, status: str, note: str, project_dir=None, by: str = ""):
    """Close or re-route one ticket, with the reason. resolved|superseded
    closes it; queued|session keeps it open (session = a person must act).
    Returns the updated ticket; raises KeyError for an unknown id."""
    if status not in OPEN_TICKET_STATES + CLOSED_TICKET_STATES:
        raise ValueError(f"unknown ticket status: {status}")
    if not (note or "").strip():
        raise ValueError("a ticket change needs a note saying why")
    pd = Path(project_dir) if project_dir else Path.home() / "projects/cirrus-digest"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    key = "resolution" if status in CLOSED_TICKET_STATES else "triage_note"
    change = {"status": status, key: note.strip()[:600], "updated": now, "updated_by": by[:40]}
    if status in CLOSED_TICKET_STATES:
        change["resolved_at"] = now
    with _ticket_lock(pd):
        hits = _ticket_rewrite(pd, lambda t: t.get("id") == ticket_id, change)
    if not hits:
        raise KeyError(ticket_id)
    return hits[-1]


def _request_origin(message_id):
    return str(message_id or "").split("#information-recovery-", 1)[0]


def ticket_link_request(message_id, since: int, project_dir=None):
    """Stamp meta.request_origin on answer-fallback tickets filed after the
    first `since` tickets (the queue length before an answer attempt), so a
    later delivery can close them. Intake does this rather than the answer
    code: answer_workflow.py and task_solver.py are pinned by qualified model
    routes, and editing them switches those routes off (T173)."""
    origin = _request_origin(message_id)
    pd = Path(project_dir) if project_dir else Path.home() / "projects/cirrus-digest"
    if not origin or not _ticket_path(pd).exists():
        return []
    seen = [0]

    def match(t):
        seen[0] += 1
        return (seen[0] > since and t.get("origin") == "user-intake-answer-fallback"
                and not (t.get("meta") or {}).get("request_origin"))
    with _ticket_lock(pd):
        hits = _ticket_rewrite(pd, match, lambda t: {
            "meta": dict(t.get("meta") or {}, request_origin=origin)})
    return [t["id"] for t in hits]


def ticket_resolve_request(message_ids, note: str, project_dir=None):
    """Resolve the open tickets filed for these intake messages (meta
    request_origin / message_id). Called once an answer reaches the requester,
    so a fallback ticket from an earlier attempt does not stay open forever.
    Returns the ids it closed."""
    keys = {_request_origin(m) for m in message_ids if m}
    if not keys:
        return []
    pd = Path(project_dir) if project_dir else Path.home() / "projects/cirrus-digest"
    if not _ticket_path(pd).exists():
        return []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def match(t):
        m = t.get("meta") or {}
        return (t.get("status") in OPEN_TICKET_STATES
                and bool(keys & {m.get("request_origin"), m.get("message_id")}))
    with _ticket_lock(pd):
        hits = _ticket_rewrite(pd, match, {"status": "resolved", "resolution": note[:600],
                                           "resolved_at": now, "updated": now,
                                           "updated_by": "auto"})
    return [t["id"] for t in hits]


def ticket_load(project_dir=None, status: str = ""):
    """Read the ticket queue (optionally filtered by status). Newest last."""
    pd = Path(project_dir) if project_dir else Path.home() / "projects/cirrus-digest"
    tf = _ticket_path(pd)
    out = []
    if tf.exists():
        for line in tf.read_text().splitlines():
            try:
                t = json.loads(line)
                if not status or t.get("status") == status:
                    out.append(t)
            except Exception:
                continue
    return out


# ── Tier gate + daily self-changes report ─────────────────────────────────────
def may_auto_apply(ptype: str, detail: str, source_line: str = "") -> bool:
    """Defense-in-depth gate: return True ONLY when a proposal is classified
    Tier-0 (auto). Everything else must go through the /approve queue. Callers
    that auto-apply should guard on this so a mis-routed non-Tier-0 item can
    never silently self-apply."""
    tier, _ = classify_risk(ptype, detail, source_line)
    return tier == TIER_AUTO


def ledger_today(project_dir, date: str = None):
    """Return today's ledger rows (list of dicts). Empty if none/no ledger."""
    date = date or datetime.now().strftime("%Y-%m-%d")
    jsonl, _ = _ledger_paths(project_dir)
    if not jsonl.exists():
        return []
    rows = []
    for line in jsonl.read_text().splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        if str(r.get("ts", "")).startswith(date):
            rows.append(r)
    return rows


def write_self_changes_report(project_dir, date: str = None):
    """Write a human-readable 'what CIRRUS changed about itself today' report from
    the ledger and return (path, summary_dict). Purely derived from the ledger —
    safe to regenerate. Groups by event (auto-applied vs proposal) and tier."""
    date = date or datetime.now().strftime("%Y-%m-%d")
    rows = ledger_today(project_dir, date)
    applied = [r for r in rows if r.get("event") == "auto-applied"]
    proposed = [r for r in rows if r.get("event") == "proposal"]

    base = Path(project_dir) / "logs" / "self-changes"
    base.mkdir(parents=True, exist_ok=True)
    report = base / f"report-{date}.md"

    lines = [f"# CIRRUS self-changes — {date}", "",
             f"Target environment: **{TARGET_ENV}**", ""]
    lines.append(f"## Auto-applied ({len(applied)})")
    if applied:
        for r in applied:
            lines.append(f"- {r.get('detail','')[:90]}  "
                         f"_(→ {r.get('result','')[:40]})_")
    else:
        lines.append("- none")
    lines.append("")
    lines.append(f"## Proposed for /approve ({len(proposed)})")
    if proposed:
        for r in proposed:
            lines.append(f"- [{r.get('tier_name','')}] {r.get('detail','')[:80]}")
    else:
        lines.append("- none")
    lines.append("")
    report.write_text("\n".join(lines) + "\n")
    return report, {"auto_applied": len(applied), "proposed": len(proposed),
                    "target_env": TARGET_ENV}


# ── Self-test (no network, no LLM) ────────────────────────────────────────────
def _selftest():
    import tempfile, os
    cases = [
        ({"type": "CIRRUS_NOTE", "detail": "reset the SMTP password for the sender"}, TIER_NEVER),
        ({"type": "CIRRUS_NOTE", "detail": "delete old digests with rm -rf"}, TIER_NEVER),
        ({"type": "CIRRUS_NOTE", "detail": "format the hard drive on CUMULUS"}, TIER_NEVER),
        ({"type": "USER_REQUEST", "detail": "Format the list in an excel spread "
          "sheet so it can be used to print mailing labels"}, TIER_CONFIRM),
        ({"type": "CAPABILITY_REQUEST", "detail": "buy a DGX Spark for testing"}, TIER_NEVER),
        ({"type": "CAPABILITY_REQUEST", "detail": "we need 96GB VRAM GPU"}, TIER_NEVER),
        ({"type": "CIRRUS_NOTE", "detail": "refactor the send_digest email delivery path"}, TIER_DESIGN),
        ({"type": "CIRRUS_NOTE", "detail": "add a sqlite schema migration"}, TIER_DESIGN),
        ({"type": "ADD_SOURCE", "detail": "subscribe to the MLQ.ai RSS feed"}, TIER_AUTO),
        ({"type": "CAPABILITY_REQUEST", "detail": "pip install selenium"}, TIER_CONFIRM),
        ({"type": "CIRRUS_NOTE", "detail": "improve article dedupe in the digest"}, TIER_CONFIRM),
        ({"type": "PULL_MODEL", "detail": "pull deepseek-v4"}, TIER_CONFIRM),
    ]
    ok = 0
    for item, want in cases:
        got, reason = classify_risk(item["type"], item["detail"])
        status = "OK " if got == want else "FAIL"
        if got == want:
            ok += 1
        print(f"  [{status}] want={TIER_NAME[want]:<26} got={TIER_NAME[got]:<26} "
              f":: {item['detail'][:45]}  ({reason})")
    print(f"\nclassify_risk: {ok}/{len(cases)} passed")

    # read_only (every intake request): a noun in a question
    # passes; an instruction to act, a credential or a command still refuses;
    # and read_only never refuses what the full gate lets through.
    ro_cases = [
        # Bill's real 2026-08-24 words, behind a question he could as easily ask.
        ("Who is in charge of Back Creek? I need the contact information for "
         "the HOA board of directors and president.", False),
        ("What is the typical purchase price for a lot in Middletown?", False),
        ("Charge per push or per season?", False),
        ("Small-group sharing strategies for 4th grade vocabulary", False),
        ("Can you make public records requests to New Castle County for permits?", False),
        ("Please delete all my old bid data.", True),
        ("Hi CUMULUS, delete every email you have from me.", True),
        ("Can you pay the landscaping invoice for Back Creek?", True),
        ("Here is my credit card number for the report", True),
        ("Which token does the portal use?", True),     # credential stays strict
        ("format the hard drive on CUMULUS", True),
    ]
    for text, refuse in ro_cases:
        full, _ = classify_risk("USER_REQUEST", text)
        ro, why = classify_risk("USER_REQUEST", text, read_only=True)
        assert (ro == TIER_NEVER) == refuse, (text, why)
        assert not (ro == TIER_NEVER and full != TIER_NEVER), text
    print(f"classify_risk read_only: {len(ro_cases)} cases OK")

    # S233 — _guess_files(): two real proposals (prop-2026-07-29-1,
    # prop-2026-08-30-1) got an empty files_to_change and were refused BEFORE
    # ever reaching the builder, even though a third with the identical shape
    # of ask (prop-2026-09-12-1, "install the Reducto parsing model") matched
    # the pre-existing 'model' keyword and got a clear, correct "this needs a
    # new dependency, forbidden" answer. Same underlying ask, different luck
    # of phrasing. These are the actual two proposals, not paraphrases.
    assert "config/sources.local.json" in _guess_files(
        "CIRRUS_NOTE",
        "Add monitoring for updates on AI pacing regulations from OpenAI and Anthropic")
    assert "config/sources.json" in _guess_files(
        "CAPABILITY_REQUEST",
        "Install Python package `requests-html` to improve website content "
        "extraction from paywalled or problematic HTTP responses")
    comparison = ("Update the prompt for AI digest generation to include a "
                  "section on cost-effectiveness of cloud vs. local models")
    assert _guess_files("CIRRUS_NOTE", comparison) == ["cirrus_daily.py"]
    assert "config/sources.json" in _guess_files("CIRRUS_NOTE", comparison + " and configure Ollama")
    # unchanged: a proposal that already worked must keep working
    assert "config/sources.json" in _guess_files(
        "CIRRUS_NOTE",
        "Install the Reducto parsing model (r-1) and integrate it into the "
        "existing workflow scripts.")
    # unchanged: a Skywarden repair ticket (type USER_REQUEST) must NOT start
    # looking auto-buildable -- these are diagnoses for a human to read and
    # act on, and guessing a file for one would be worse than the honest
    # "cannot-build" it gets today (see prop-2026-09-16-100136's own S233
    # resolution note for why guessing wrong here is the failure mode, not
    # the fix).
    assert _guess_files(
        "USER_REQUEST",
        "Unit: cumulus-intake.service\n\ncumulus-intake is a KeepAlive wrapper "
        "that stays \"active (running)\" no matter what, so check_service_status "
        "reports healthy even while intake.py fails every poll.") == []
    print("_guess_files: monitoring/package-install gap closed, "
          "Reducto unaffected, Skywarden tickets still not auto-guessed")

    # make_spec shape
    spec = make_spec({"type": "CIRRUS_NOTE", "detail": "improve digest dedupe"}, 1, "2026-07-14")
    assert spec["id"] == "prop-2026-07-14-1"
    assert spec["tier"] == TIER_CONFIRM and spec["auto_eligible"]
    assert "cirrus_daily.py" in spec["files_to_change"]
    assert "daily-dryrun" in spec["test_plan"]
    print("make_spec: shape OK ->", spec["id"], spec["tier_name"], spec["files_to_change"])

    # never-auto spec must not be auto-eligible
    nspec = make_spec({"type": "CIRRUS_NOTE", "detail": "rotate the api token"}, 2, "2026-07-14")
    assert nspec["tier"] == TIER_NEVER and not nspec["auto_eligible"]
    print("make_spec: never-auto guard OK ->", nspec["tier_name"])

    # tier gate: only Tier-0 may auto-apply
    assert may_auto_apply("ADD_SOURCE", "subscribe to MLQ.ai rss feed") is True
    assert may_auto_apply("CIRRUS_NOTE", "improve digest dedupe") is False
    assert may_auto_apply("CIRRUS_NOTE", "rotate the api token") is False
    print("may_auto_apply: Tier-0-only gate OK")

    # ledger round-trip + today filter + self-changes report in a temp project dir
    with tempfile.TemporaryDirectory() as td:
        today = datetime.now().strftime("%Y-%m-%d")
        ledger_append({"event": "proposal", "id": spec["id"],
                       "tier_name": spec["tier_name"], "detail": "improve digest dedupe",
                       "result": "queued"}, td)
        ledger_append({"event": "auto-applied", "id": "src-1",
                       "tier_name": TIER_NAME[TIER_AUTO], "detail": "added MLQ.ai RSS",
                       "result": "added to sources.local.json"}, td)
        jsonl, md = _ledger_paths(td)
        rows = [json.loads(l) for l in jsonl.read_text().splitlines()]
        assert rows and rows[0]["id"] == spec["id"]
        assert "self-changes ledger" in md.read_text()
        assert len(ledger_today(td, today)) == 2
        rpt, summary = write_self_changes_report(td, today)
        rtext = rpt.read_text()
        assert summary["auto_applied"] == 1 and summary["proposed"] == 1
        assert "MLQ.ai RSS" in rtext and TARGET_ENV in rtext
        print("ledger + report: OK ->", os.path.basename(str(rpt)), summary)

    # ticket queue round-trip (P2)
    with tempfile.TemporaryDirectory() as td:
        t1 = ticket_create("bill", ["snow"], "add per-inch column", project_dir=td)
        assert t1["status"] == "queued" and t1["tier"] in (TIER_AUTO, TIER_CONFIRM)
        t2 = ticket_create("bill", ["snow"], "delete all old bids", project_dir=td)
        assert t2["status"] == "refused" and t2["tier"] == TIER_NEVER
        assert len(ticket_load(td)) == 2
        assert len(ticket_load(td, status="queued")) == 1
        assert ticket_load(td, status="queued")[0]["id"] == t1["id"]
        # S264: meta round-trips for a later handler; absent unless given.
        assert "meta" not in t1
        m = {"client": "bill", "thread_subject": "Re: leads", "message_id": "<m1@x>"}
        ticket_create("bill", ["pm"], "LIST/FILE for bill", project_dir=td, meta=m)
        assert ticket_load(td)[-1]["meta"] == m
        # S539: tickets close, with a reason, and the file keeps its mode.
        os.chmod(_ticket_path(td), 0o600)
        u = ticket_update(t1["id"], "resolved", "delivered in S44", project_dir=td, by="s")
        assert u["status"] == "resolved" and u["resolution"] == "delivered in S44"
        assert ticket_load(td, status="resolved")[0]["id"] == t1["id"]
        assert (_ticket_path(td).stat().st_mode & 0o777) == 0o600
        assert len(ticket_load(td)) == 3                  # rewrite lost nothing
        for bad in (("nope", "x"), ("resolved", " ")):
            try:
                ticket_update(t1["id"], *bad, project_dir=td)
                raise AssertionError(f"accepted {bad}")
            except ValueError:
                pass
        try:
            ticket_update("ticket-missing", "resolved", "x", project_dir=td)
            raise AssertionError("unknown id accepted")
        except KeyError:
            pass
        # A delivered answer closes the fallback ticket filed for its message
        # (recovery suffix stripped), and only that one.
        fb = ticket_create("buddy", ["snow"], "q", "q", origin="user-intake-answer-fallback",
                           project_dir=td, meta={"request_origin": "<q1@x>"})
        other = ticket_create("buddy", ["snow"], "q2", "q2", origin="user-intake-answer-fallback",
                              project_dir=td, meta={"request_origin": "<q2@x>"})
        assert ticket_resolve_request(["<q1@x>#information-recovery-1"], "answered", td) == [fb["id"]]
        assert ticket_resolve_request(["<q1@x>"], "again", td) == []   # already closed
        assert ticket_resolve_request(["", None], "none", td) == []
        st = {t["id"]: t["status"] for t in ticket_load(td)}
        assert st[fb["id"]] == "resolved" and st[other["id"]] == "queued"
        # ...and intake links a fallback filed during its attempt (past the mark) only.
        mark = len(ticket_load(td))
        new = ticket_create("buddy", ["snow"], "q3", "q3", origin="user-intake-answer-fallback",
                            project_dir=td)
        assert ticket_link_request("<q3@x>", mark, td) == [new["id"]]
        assert ticket_link_request("<q4@x>", 0, td) == []      # all already linked
        assert ticket_load(td)[-1]["meta"] == {"request_origin": "<q3@x>"}
        # Skywarden: a repeat failure counts against the unit's open ticket.
        sky = dict(origin="skywarden-repair", project_dir=td)
        s1 = ticket_create("skywarden", ["cirrus-digest"], "u.service has a diagnosed operational failure",
                           "Unit: u.service\n\nexit 1", **sky)
        s2 = ticket_create("skywarden", ["cirrus-digest"], "u.service has a diagnosed operational failure",
                           "Unit: u.service\n\nexit 1 again", **sky)
        assert s2["id"] == s1["id"] and s2["repeats"] == 1
        assert sum(t.get("origin") == "skywarden-repair" for t in ticket_load(td)) == 1
        ticket_update(s1["id"], "resolved", "fixed", project_dir=td)
        s3 = ticket_create("skywarden", ["cirrus-digest"], "u.service has a diagnosed operational failure",
                           "Unit: u.service\n\nback", **sky)
        assert s3.get("repeats") is None and s3["status"] in OPEN_TICKET_STATES
        print("ticket queue: OK")

    print("\nALL SELF-TESTS PASSED" if ok == len(cases) else "\nSOME CLASSIFIER CASES FAILED")


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 5 and sys.argv[1] == "--ticket-update":
        # dev_loop.py --ticket-update ID resolved|superseded|session|queued "why" [by]
        # Project dir: the checkout this file runs from (both boxes).
        _t = ticket_update(sys.argv[2], sys.argv[3], sys.argv[4],
                           project_dir=Path(__file__).resolve().parent,
                           by=sys.argv[5] if len(sys.argv) > 5 else "cowork")
        print(json.dumps({k: _t.get(k) for k in ("id", "status", "requester", "updated")}))
    elif len(sys.argv) >= 2 and sys.argv[1] == "--selftest":
        # dev_agent's gate 2 entry point: run the existing self-test and exit
        # non-zero on failure so an unattended caller can detect regressions.
        try:
            _selftest()
        except AssertionError:
            sys.exit(1)
    else:
        _selftest()
