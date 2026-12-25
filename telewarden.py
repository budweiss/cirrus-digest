#!/usr/bin/env python3
"""
telewarden.py  (S613, 2026-11-11) -- Telewarden step two, part 2a, on CIRRUS
===============================================================================
Reads every warning Buddy gets on Telegram and keeps one case per distinct
problem, so each one gets explained and then fixed. Plan and approval:
docs/sessions/S609-HANDOFF-telewarden-step-two-plan.md (Buddy approved 11-11).

Since S685 (Buddy, 11-25: handle it first, message me only if it can't be
resolved) monitor jobs hand their warnings and notices to it instead of
Telegram: telegram_outbox.hold() writes them as held copies, which it reads
like any other. That holds only while this pass renews its lease on each host
(renew_leases), so a stopped or failing Telewarden lets every message through
again. Every other job still sends directly; for those it reads copies.

Sources, each with its own cursor (a failed read never advances it):
  cirrus     logs/telegram-outbox.jsonl on this box (step one, S592)
  cumulus1   the same file on cumulus1, read-only over the LAN
  skywarden  notify rows in Skywarden's ledger on cumulus1 (full summary since S685;
             its pass summaries are held there, not sent, while this pass renews a lease)
  nimbus     rows the MacBook forwarder delivers (--ingest-nimbus)

Each message is sorted as own (Telewarden's), private, routine, info or
warning. A warning's lines become cases by fingerprint (job + text with numbers
stripped), so a repeat adds to a count instead of making a new case. Private
jobs are counted and never stored as text: a cloud session reads these cases.
Explanations are facts (who sent it, how often, what the job's ledger says)
plus the known-case notes from the review. Fixes are made by the scheduled
telewarden-fix session under rule 3a, which records them here with --set.

  python3 telewarden.py                 one pass (the LaunchDaemon, every 5 min)
  python3 telewarden.py --brief         the morning-brief section
  python3 telewarden.py --open [--json] cases waiting for a fix or a decision
  python3 telewarden.py --case ID       one case in full
  python3 telewarden.py --set ID STATUS "note" [--commit C] [--undo U] [--verify-after H]
  python3 telewarden.py --log-change "text"   an improvement for the weekly recap
  python3 telewarden.py --weekly        preview the weekly recap
  python3 telewarden.py --notify "text" one Telegram to Buddy (manual use)
  python3 telewarden.py --ingest-nimbus < rows.jsonl    (the MacBook forwarder)
  python3 telewarden.py --selftest

Messages to Buddy (Buddy, 11-11: "Notify me only if it can't be correct"):
only when a case moves to needs-buddy, plus one weekly recap after Sunday
18:00 of what was corrected or improved. A fix, a verification or a
regression sends nothing; the fixer takes regressed cases first.

Kill switch: create logs/telewarden/disabled. Passes, notices and --set stop;
the step-one copies keep running on their own.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
C1 = "buddy@192.168.0.204"                      # same LAN route as job_status.REMOTE_HOST
C1_OUTBOX = "cirrus-digest/logs/telegram-outbox.jsonl"
C1_LEDGER = "cirrus-digest/logs/jobs-status.json"
SKY = ["sudo", "-n", "-u", "cumulus-supervisor", "/opt/cumulus-supervisor/venv/bin/python3", "-"]
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
SOURCES = ("cirrus", "cumulus1", "skywarden", "nimbus")
HEARTBEATS = None        # logs/heartbeats.json (the MacBook's pings); tests override

STATUSES = ("new", "explained", "fixing", "fixed", "verified", "regressed",
            "needs-buddy", "accepted")
SETTABLE = ("new", "explained", "fixing", "fixed", "needs-buddy", "accepted")
OPEN = ("new", "explained", "regressed")         # waiting for the fixer
VERIFY_H = 48            # a fix with no recurrence for this long is verified
STUCK_H = 72             # target is 24h; three days open means the fixer is stuck
# S663: a case outside the repair worker's scope waits for a session, listed in the
# brief. It messages Buddy only once it has waited WAIT_H and is still happening.
WAIT_H = 72
WAITING_NOTE = "CIRRUS repair worker: outside its automatic repair scope, waiting for a session"
# S696: Bill's 11-28 10:10 email waited 21 h. The research agent's one-off "could not answer"
# Telegram became a case parked as waiting (72 h, and only if seen again within a day, which
# a one-off message never is), and its 2-hour alert matched no warning word, so it made no
# case. Each pass now reads both boxes' own record of client email (client_request_trace,
# read-only, no model) and opens one needs-buddy case for a request still unanswered
# CLIENT_WAIT_H after it arrived: no automated route is answering it. The case closes
# itself when the trace shows an answer.
# S814: Buddy's 12-19 requests sat four days as "queued" tickets. Only Skywarden's
# repair tickets are ever built from that queue, and the check above skips Buddy's own
# mail. Each pass also reads both boxes' open request tickets (client_watch, read-only,
# ids and ages only) and keeps one case per ticket older than a day. The case waits for a
# session like other work outside the fixer's scope: listed in the brief, one message to
# Buddy after WAIT_H more. It closes itself when the ticket is closed.
CLIENT_WAIT_H = 6
CLIENT_DAYS = 3
# S701: needs-buddy cases never left the list: on 11-30 15 were open, 7 of them with no
# occurrence for 3-10 days (outage send failures, a fixed empty reply, a one-off scan
# failure), which buried the live ones. A needs-buddy case quiet for QUIET_H closes
# itself (accepted, QUIET_NOTE) and reopens as needs-buddy, without a new message (he was
# told once), if it occurs again. Client-request cases close only on a verified answer.
QUIET_H = 72
QUIET_NOTE = "quiet: no occurrence for 3 days; reopens if it comes back"
CLIENT_DONE = ("sent_verified", "noted", "waiting_on_client")   # = client_research_agent.DONE
WEEKLY_DAY, WEEKLY_HOUR = 6, 18   # Sunday 18:00: Buddy's "recap at the end of the week"
RECAP_MAX = 10           # S707: closed cases listed by name in the weekly recap
SOURCE_ALARM_H = 1       # a source failing this long counts against the pass
SILENT_H = 36            # a box that sends daily has stopped copying
NOTIFY_PER_DAY = 6

PRIVATE_JOBS = {"stock_schedule", "personal_schedule", "stockscorecard",
                "stock_scorecard", "holdings_download_watch", "personal_input_sync",
                "strike", "strike_desk", "stock_pickers",
                # S685: jobs_check names them by ledger name; these lines went to
                # the worker's cloud fallback as "jobs_check" cases.
                "stockam", "stockpm", "stockdiscovery", "personalopinion"}
# A line in a digest (jobs_check) that reports one of them: its own private case.
PRIVATE_NAME_RE = re.compile(r"(?i)\b(stock(?:am|pm|discovery|scorecard|_schedule)|"
                             r"personal_?opinion|personal_schedule)\b")
PRIVATE_RE = re.compile(
    r"(?i)\b(holdings?|portfolio|brokerage|cost basis|shares|positions?|tickers?|"
    r"dividends?|strike|options? (desk|trade|chain)|seeking alpha|net worth|"
    r"account balance|ira|401k|buy|sell)\b")
ROUTINE_JOBS = {"morning_brief", "cumulus_daily_brief", "shore_schedule"}
ROUTINE_RE = re.compile(r"(?i)^(daily (check|review)|status pass|✅)")
WATCHDOG_FIXED_RE = re.compile(r"\W*\*?CIRRUS watchdog\*? \(repaired\)")
WARN_RE = re.compile(
    r"(?i)(fail|error|exception|traceback|❌|⚠|warn|overdue|stale|\bdown\b|"
    r"unreachable|timed? ?out|not completed|missing|cut off|empty repl|refus|"
    r"needs attention|expir|exit code|unavailable|denied|stalled|degraded|"
    r"human needed|could not|cannot|unreadable)")

# Known cases from the 11-11 review. Matched on (job, line) before anything else.
KNOWN = [
    {"id": "case-1", "job": r"^renewal_recovery$", "text": r"missed-run attempt has not completed",
     "status": "explained",
     "title": "Renewal recovery calls a finished review unavailable (Case 1)",
     "explanation": "False alarm. The 10:00 review finished with records waiting on evidence, "
                    "which ends ok=false; recovery reads that as 'not completed'. Fix at the "
                    "source: say 'completed, N waiting on evidence' for a finished run."},
    {"id": "case-f3", "job": r"^jobs_check$", "text": r"foundationrenewalauto.*fail",
     "status": "explained",
     "title": "jobs_check marks a finished auto-review FAILED (F3)",
     "explanation": "Same root as Case 1: a completed review with records waiting on evidence "
                    "is recorded as failed. Fix with Case 1."},
    # Only the false claim: after the S613 heartbeat fix a failed run reports
    # "(degraded) ... NOT REPAIRED", which is its own case, not this one coming back.
    {"id": "case-2", "job": r"^cirrus_bot$", "text": r"\(repaired\).*last exit code",
     "status": "explained",
     "title": "MacBook heartbeat counts a reload as 'repaired' (Case 2)",
     "explanation": "The heartbeat reloads an agent whose last run failed and reports it "
                    "repaired; the reload clears the exit code, so a job failing every night "
                    "never reaches HUMAN NEEDED. The autoupdate cause was fixed 11-10 (T198). "
                    "Remaining fix: count 'repaired' only after the job's next run succeeds."},
    {"id": "case-f4", "job": r"^skywarden$", "text": r"foundation-renewal\.service",
     "status": "explained",
     "title": "foundation-renewal exits 1 on a gate failure and reads as a crash (F4)",
     "explanation": "The run completes and sends its packet notice, but exits 1 when any gate "
                    "fails, so systemd, Skywarden and jobs_check report a failure. Give it a "
                    "separate 'review needed' result (check supervisor/alert_policy.py)."},
    {"id": "case-vendor", "job": r"^vendor_mail_watch$", "text": r".", "nosample": True,
     "status": "needs-buddy",
     "title": "Vendor-mail reminder open",
     "explanation": "Buddy closed all 36 earlier reminders on 11-14 and 11-15 (no process uses "
                    "NordVPN or Anedot). Payment and spend-limit reminders are Buddy's call; "
                    "close one with vendor_mail_watch.py --resolve <id> once handled."},
    {"id": "case-aggie", "job": r"^client_contact_daily$", "text": r"tool unused",
     "status": "needs-buddy",
     "title": "Nightly 'aggie - tool unused' line",
     "explanation": "True but unchanged every night. Whether Aggie is still an active client "
                    "is Buddy's call."},
    {"id": "case-r1", "job": r"^foundation_renewal$", "text": r"renewal packet",
     "status": "explained",
     "title": "Foundation approvals need renewal",
     "explanation": "Real. Approvals run on a 7-day review; the daily job asks for "
                    "'review the renewal packet'. A session renews them (S316 procedure)."},
]


# ── storage ──────────────────────────────────────────────────────────────────
def base():
    return Path(os.environ.get("TELEWARDEN_DIR") or HERE / "logs" / "telewarden")


def _load(name, default):
    p = base() / name
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        return default
    except ValueError:
        # never let a torn file mean "empty": keep it aside, start clean
        p.replace(p.with_suffix(p.suffix + f".corrupt-{int(time.time())}"))
        return default


def _save(name, data):
    p = base() / name
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(str(tmp), str(p))


def _append(name, rows):
    if not rows:
        return
    p = base() / name
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists() and p.stat().st_size > 10 * 1024 * 1024:
        p.replace(p.with_suffix(p.suffix + ".1"))
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


class _Lock:
    def __enter__(self):
        import fcntl
        base().mkdir(parents=True, exist_ok=True)
        self.fd = os.open(str(base() / "lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        os.close(self.fd)


def disabled():
    return (base() / "disabled").exists()


# ── reading sources ──────────────────────────────────────────────────────────
def _epoch(ts):
    """Outbox ts '2026-11-09T19:20:55-0500', Skywarden '2026-11-10 04:55:38'
    (local), or a number. Returns None when it cannot be read."""
    if isinstance(ts, (int, float)):
        return float(ts)
    ts = str(ts or "")
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            d = datetime.strptime(ts, fmt)
            return d.timestamp()
        except ValueError:
            continue
    return None


def _rid(line):
    return hashlib.sha1(line.encode("utf-8", "replace")).hexdigest()[:16]


def parse_jsonl(text, source):
    """Outbox-shaped lines -> rows with t (epoch) and rid. Bad lines are skipped."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        t = _epoch(r.get("t", r.get("ts")))
        if t is None:
            continue
        out.append({"t": t, "rid": _rid(line), "source": source,
                    "job": str(r.get("job") or "?"), "ok": r.get("ok"),
                    "kind": r.get("kind"), "text": str(r.get("text") or ""),
                    "held": r.get("held") is True})
    return out


def _tail_local(path):
    p = Path(path)
    chunks = []
    for q in (Path(str(p) + ".1"), p):          # a rotated copy still holds new rows
        try:
            chunks.append("\n".join(q.read_text(errors="replace").splitlines()[-3000:]))
        except FileNotFoundError:
            pass
    return "\n".join(chunks)


def read_cirrus():
    return parse_jsonl(_tail_local(HERE / "logs" / "telegram-outbox.jsonl"), "cirrus")


def read_cumulus1():
    cmd = f"{{ tail -n 1000 {C1_OUTBOX}.1 2>/dev/null; tail -n 3000 {C1_OUTBOX}; }}"
    r = subprocess.run(SSH + ["-n", C1, cmd], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"ssh rc {r.returncode}")
    return parse_jsonl(r.stdout, "cumulus1")


_SKY_SCRIPT = r'''
import json, sys, time
from datetime import datetime
since = float(sys.argv[1])
for line in open("/opt/cumulus-supervisor/state/ledger.jsonl"):
    try:
        r = json.loads(line)
    except ValueError:
        continue
    if r.get("event") != "notify":
        continue
    try:
        t = datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S").timestamp()
    except Exception:
        continue
    if t >= since:
        held = r.get("held") is True
        print(json.dumps({"t": t, "job": "skywarden", "kind": r.get("kind"), "held": held,
                          "ok": None if held else r.get("result") == "sent",
                          "text": r.get("summary") or r.get("detail", "")}))
'''
# S685: Skywarden holds its pass summaries only while this lease is fresh.
_SKY_LEASE = r'''
from pathlib import Path
Path("/opt/cumulus-supervisor/state/telewarden-lease").touch()
'''


def read_skywarden(since):
    r = subprocess.run(SSH + [C1] + SKY + [str(int(since))], input=_SKY_SCRIPT,
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"ssh rc {r.returncode}")
    return parse_jsonl(r.stdout, "skywarden")


def read_nimbus():
    return parse_jsonl(_tail_local(base() / "nimbus-outbox.jsonl"), "nimbus")


def new_rows(rows, cursor):
    """Rows after the cursor. cursor = {"t": epoch, "ids": [rids at t]}."""
    t0, seen = cursor.get("t", 0.0), set(cursor.get("ids", []))
    fresh = [r for r in rows if r["t"] > t0 or (r["t"] == t0 and r["rid"] not in seen)]
    fresh.sort(key=lambda r: r["t"])
    return fresh


def advance(cursor, fresh):
    if not fresh:
        return cursor
    t = fresh[-1]["t"]
    ids = [r["rid"] for r in fresh if r["t"] == t]
    if t == cursor.get("t"):
        ids = list(set(cursor.get("ids", [])) | set(ids))
    return {"t": t, "ids": ids}


# ── sorting ──────────────────────────────────────────────────────────────────
# S699: Bill's 07:23 and 10:10 "Re: Research" requests shared case tw-87a890cd3e, because
# the hex rule in norm() folds every id to <id>. A client request tag keeps its id, spelled
# with letters and moved to the front so neither that rule nor the 160-character cut drops it.
REQUEST_TAG_RE = re.compile(r"\[request ([0-9a-f]{12})\]")
_HEX_LETTERS = str.maketrans("0123456789", "ghijklmnop")


def norm(s):
    s = s.lower()
    tag = REQUEST_TAG_RE.search(s)
    if tag:
        s = "request" + tag[1].translate(_HEX_LETTERS) + " " + s.replace(tag[0], " ")
    s = re.sub(r"https?://\S+", "<url>", s)
    s = re.sub(r"[*_`]", "", s)
    s = re.sub(r"\b[0-9a-f]{7,}\b", "<id>", s)
    s = re.sub(r"\d+", "#", s)
    s = re.sub(r"[^\w#<>%.:/+ -]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()[:160]


# S623: "clean, 0 overdue" in a Skywarden all-clear made a case; a zero count is not a warning.
# S685: Skywarden's full all-clears say "nothing overdue", "no failed units".
# S825: "nothing newly overdue or failed" counted, because only its first word was dropped.
ZERO_RE = re.compile(r"(?i)\b(?:0|no|nothing|none) (?:[\w-]+ )?(?:overdue|fail\w*|errors?|warn\w*|missing|stale|expired)(?:\(s\))?"
                     r"(?: or (?:overdue|fail\w*|errors?|warn\w*|missing|stale|expired)\b)?")
# S624: Skywarden's "billsnow: NOT actually stalled" all-clear made three cases.
NOT_RE = re.compile(r"(?i)\bnot (?:actually |really )?(?:a (?:systemd )?failure|an? error|stalled|stale|failing|down|missing|overdue|degraded)\b")
# S724: Skywarden's "billsnow: NOT a defect ... the flag reads like a stalled job but
# is a quiet-season false positive" made case tw-a04e01f32b 17 times (12-01 to 12-08).
# Only the "reads like X but is a false positive" clause is dropped; any other failure
# word in the line still counts.
FALSE_POS_RE = re.compile(r"(?i)\b(?:reads|looks) like an? [^.;]{0,60}? but (?:is|was) an? [^.;]{0,40}?false positive\b")


def _clip(s, n):
    """At most n chars. A cut ends on a whole word with "…", never mid-word: Buddy
    read cut-off notices such as 'error="LLM request failed: co' (S664)."""
    s = str(s or "")
    if len(s) <= n:
        return s
    cut = s[:n - 1]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > n // 2 else cut).rstrip(" ,;:-") + "…"


def _warns(s):
    return WARN_RE.search(FALSE_POS_RE.sub("", NOT_RE.sub("", ZERO_RE.sub("", s))))


# S685: Skywarden's pass summaries arrive in full. Each finding names a unit or job;
# one case per name, so a daily repeat adds to a count. Before, the first 80
# characters of each summary made a new case: 25 cases of count 1 by 11-25.
SKY_DECISION_RE = re.compile(r"^Skywarden (?:needs direction|requests one Opus pass|request \S+:)")
SKY_NAME_RE = re.compile(
    r"(?i)\b(?:unit|failed_runs|stalled|overdue|blind|unreadable):([\w@.-]+)"
    r"|\b([a-z0-9][\w@-]*\.(?:service|timer))\b"
    r"|^\W*([a-z][\w.@-]{2,40})(?: \([^)]*\))?:\s")
SKY_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z(\[•])|\s+•\s+|\s+(?=\(\d\)\s)")
NAME_START_RE = re.compile(r"^\W*([\w.@-]+)(?: \([^)]*\))?:\s")
# Words that open a sentence ("Checked: ...", "NEW: ..."), not a unit or job name.
SKY_NOT_NAMES = {"checked", "check", "new", "ok", "note", "review", "verified", "summary",
                 "daily", "incident", "heartbeat", "result", "results", "findings", "status",
                 "update", "correction", "fixed", "still", "done", "cumulus", "cirrus", "both",
                 "found", "skywarden", "journal"}


def sky_key(item):
    for m in SKY_NAME_RE.finditer(item or ""):
        raw = next(g for g in m.groups() if g).lower()
        if raw in SKY_NOT_NAMES:
            continue
        name = re.sub(r"\.(?:service|timer)$", "", raw)
        name = name[len("cirrus-"):] if name.startswith("cirrus-") else name
        key = re.sub(r"[^a-z0-9]", "", name)[:60]
        if key:
            return key
    return None


def _finding_line(line):
    m = NAME_START_RE.match(line)
    return bool(m) and m[1].lower() not in SKY_NOT_NAMES and len(line) <= 300


# S707: Skywarden's verdict that a flagged job is fine ("flagged overdue — ACTUALLY
# RUNNING (activating) at check time") is an all-clear, not a finding.
SKY_ALLCLEAR_RE = re.compile(r"(?i)\bactually (?:healthy|running|ok|fine|active)\b")


def sky_items(text):
    """Warning findings in a Skywarden summary: its contract (supervisor/CLAUDE.md
    sec 6) puts a headline first, one finding per line, and an OK: line last. An
    older single-paragraph summary is split into sentences.
    S707: a sentence that names no unit or job is Skywarden's reasoning about the
    finding before it ("Not a systemd failure, not allowlisted for restart."), so it
    joins that finding. Alone, 51 such sentences became cases of their own (11-19 to
    12-03), most of the 101 the 12-03 brief listed as waiting for a session."""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    parts = []
    for l in lines[1:] if len(lines) > 1 else lines:
        if re.match(r"(?i)^OK\b", l):
            continue
        for x in ([l] if _finding_line(l)
                  else [x.strip() for x in SKY_SPLIT_RE.split(l) if x.strip()]):
            if parts and sky_key(parts[-1]) and not sky_key(x):
                parts[-1] += " " + x
            else:
                parts.append(x)
    return [x for x in parts if sky_warning(x)][:20]


# S785: Skywarden's daily pass restates an issue that already has a decision and an
# owner ("confirmed REFUSED disposition already on file, owner Cowork implementation
# review; no new action"; "ledger incident is pre-existing (already under Cowork
# implementation review)"). Read as a warning, each restatement refreshed the case,
# so it never went quiet: rime-health counted 15 times 12-13 to 12-18 and the
# foundationrenewalcumulus sentence 9 times since 11-30, both parked "waiting for a
# session" with nothing for a session to do. Both halves are required -- an existing
# disposition AND "nothing new" -- so a report that a client request is stuck, or that
# an owner merely exists, still counts. If Skywarden stops saying it is already
# handled, the next finding reopens the case as before.
SKY_ALREADY_HANDLED_RE = re.compile(
    r"(?i)\balready (?:on file|under\b|assigned\b|dispositioned|owned)")
SKY_NOTHING_NEW_RE = re.compile(r"(?i)\b(?:no new action|pre-existing|preexisting)\b")


def sky_restatement(text):
    return bool(SKY_ALREADY_HANDLED_RE.search(text) and SKY_NOTHING_NEW_RE.search(text))


def sky_warning(text):
    if sky_restatement(text):
        return False
    # A healthy service may still have unfinished requests. Only discard the
    # superseded diagnosis before an explicit all-clear, not the remaining work.
    clear = SKY_ALLCLEAR_RE.search(text)
    remaining = text
    if clear and re.search(r"(?i)\bflagged\b", text[:clear.start()]):
        # Only the flagged diagnosis in this clause is superseded. Independent
        # failures earlier in the finding must survive a later service all-clear.
        prefix = re.split(r";|\.\s+", text[:clear.start()])
        remaining = "; ".join(prefix[:-1]) + text[clear.end():]
    return bool(_warns(remaining) or re.search(
        r"(?i)\b[1-9]\d* (?:blocked_no_worker requests|open tickets)\b", text))


# S825: a digest's section heading ("*errors (no change):*") became a case of its own beside the
# line under it, and the repair worker sent Buddy a "Needs you" for each heading on 12-24.
HEADING_RE = re.compile(r"^[^\w]*[^\n]{1,60}:[*_\s]*$")
# jobs_check's own mark for "failed once, recorded, warns if the next run fails too" (S724).
HANDLED_MARK = "☑"


def warning_items(text):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    lines = [l for l in lines if not l.startswith(HANDLED_MARK)]
    if len(lines) <= 2:
        whole = " ".join(lines)
        return [whole] if _warns(whole) else []
    items = [l for l in lines if _warns(l)]
    if any(not HEADING_RE.match(l) for l in items):   # a heading alone still counts
        items = [l for l in items if l == lines[0] or not HEADING_RE.match(l)]
    if len(items) > 1 and items[0] == lines[0]:   # a digest's title line is not a problem
        items = items[1:]
    return items[:20]


def is_private(row):
    return row["job"] in PRIVATE_JOBS or bool(PRIVATE_RE.search(row["text"]))


def classify(row):
    """-> (kind, [(case_id, item)]). Private items carry no text."""
    job, text = row["job"], row["text"]
    # S621: the CIRRUS worker's own notices are recorded as job telewarden_worker;
    # reading them back made a new case for each needs-buddy message.
    # S664: a long notice goes in parts headed "🛡 Telewarden (1/2): ".
    if job in ("telewarden", "telewarden_worker") or text.startswith("🛡 Telewarden"):
        return "own", []
    if row.get("kind") == "off":                 # a paused Nimbus heartbeat, not a failure (F6)
        return "off", []
    sky = row.get("source") == "skywarden"
    if sky and (row.get("kind") in ("guidance", "opus") or SKY_DECISION_RE.match(text)):
        return "decision", []                    # Buddy has it; Telewarden cannot decide it
    if not sky and (job in ROUTINE_JOBS or ROUTINE_RE.search(text.strip())):
        return "routine", []
    if job == "cirrus_watchdog" and WATCHDOG_FIXED_RE.match(text):
        return "info", []                        # S701: it repaired this itself; no case

    items = sky_items(text) if sky else warning_items(text)
    if is_private(row):
        if not items:
            return "private", []
        cid = "tw-" + hashlib.sha1(f"private|{row['source']}|{job}".encode()).hexdigest()[:10]
        return "private-warning", [(cid, "")]
    if not items:
        return "info", []
    out = []
    for item in items:
        m = PRIVATE_NAME_RE.search(item)
        if m:                                    # S685: counted only, no text kept
            name = m[1].lower()
            cid = "tw-" + hashlib.sha1(f"private|{row['source']}|{job}|{name}".encode()).hexdigest()[:10]
            if cid not in [c[0] for c in out]:
                out.append((cid, "", name))
            continue
        cid = None
        for k in KNOWN:
            if re.search(k["job"], job) and re.search(k["text"], item, re.I):
                cid = k["id"]
                break
        if cid is None and sky and sky_key(item):
            cid = "tw-" + hashlib.sha1(f"skywarden|{job}|unit:{sky_key(item)}".encode()).hexdigest()[:10]
        if cid is None:
            cid = "tw-" + hashlib.sha1(
                f"{row['source']}|{job}|{norm(item)}".encode()).hexdigest()[:10]
        if cid not in [c[0] for c in out]:
            out.append((cid, item))
    return "warning", out


# ── explanations (facts, no model) ───────────────────────────────────────────
def _ledger(source, cache):
    if source in cache:
        return cache[source]
    data = {}
    try:
        if source == "cirrus":
            data = json.loads((HERE / "logs" / "jobs-status.json").read_text())
        elif source == "cumulus1":
            r = subprocess.run(SSH + ["-n", C1, f"cat {C1_LEDGER}"],
                               capture_output=True, text=True, timeout=30)
            data = json.loads(r.stdout) if r.returncode == 0 else {}
    except Exception:
        data = {}
    cache[source] = data
    return data


def explain(case, cache):
    when = time.strftime("%m-%d %H:%M", time.localtime(case["first"]))
    bits = [f"Sent by {case['job']} via {case['source']}; first seen {when}."]
    led = _ledger(case["source"], cache)
    for name in (case["job"], case["job"].replace("_", "")):
        row = led.get(name) if isinstance(led, dict) else None
        if isinstance(row, dict):
            res = "ok" if row.get("ok") else "failed"
            bits.append(f"Its ledger ({name}): last run {res} at "
                        f"{str(row.get('last_run') or '?')[:16]}"
                        + (f" - {str(row.get('note'))[:120]}" if row.get("note") else "") + ".")
            break
    if case["private"]:
        bits.append("Private job: counted only. Diagnose on an owned host with a local model.")
    elif case["source"] == "cirrus" and (HERE / f"{case['job']}.py").exists():
        bits.append(f"Source: {case['job']}.py on CIRRUS.")
    return " ".join(bits)


# ── cases ────────────────────────────────────────────────────────────────────
def _day(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


# jobs_check's own line format: "⚠️ name (HOST): 2026-11-07T09:30 FAILED — ...".
STAMP_RE = re.compile(r"^\W*[\w.-]+(?: \([^)]*\))?: (20\d\d-\d\d-\d\dT\d\d:\d\d)\b")


def _item_time(item, job):
    """The run time a jobs_check line reports (host-local). None for anything
    else: a date elsewhere in a warning is not its failure time."""
    m = STAMP_RE.match(item or "") if job == "jobs_check" else None
    try:
        return time.mktime(time.strptime(m[1], "%Y-%m-%dT%H:%M")) if m else None
    except ValueError:
        return None


def touch_case(cases, cid, row, item, now, cache, notices):
    k = next((k for k in KNOWN if k["id"] == cid), None)
    c = cases.get(cid)
    if c is None:
        private = item == "" and cid.startswith("tw-") and k is None
        c = cases[cid] = {
            "id": cid, "source": row["source"], "job": row["job"], "private": private,
            "title": (k["title"] if k else
                      f"{row['job']}: warning (text kept on the host)" if private else
                      _clip(item, 120)),
            "sample": "" if private or (k and k.get("nosample")) else item[:500],
            "first": row["t"], "last": row["t"], "count": 0, "days": {},
            "status": k["status"] if k else "new", "history": [],
            "explanation": k["explanation"] if k else "", "fixed_at": None}
        if not k:
            c["explanation"] = explain(c, cache)
        c["history"].append({"t": now, "status": c["status"], "note": "first seen"})
    if (c["status"] == "accepted" and c.get("quiet_at") and row["t"] > c["quiet_at"]):
        c.pop("quiet_at")
        if c.pop("quiet_from", None) == "waiting":   # S707: never reported, so not his yet
            c["status"] = "new"
            c["history"].append({"t": now, "status": "new",
                                 "note": "came back after going quiet; the repair worker takes it again"})
        else:
            c["status"] = "needs-buddy"
            c["history"].append({"t": now, "status": "needs-buddy",
                                 "note": "came back after going quiet; already reported, no new message"})
    # Keep the latest occurrence as evidence; old deliveries cannot overwrite it.
    if row["t"] >= c["last"] and not c.get("private") and not (k and k.get("nosample")):
        c["sample"] = item[:500]
        if not k:
            c["title"] = _clip(item, 120)
    c["count"] += 1
    c["last"] = max(c["last"], row["t"])
    d = _day(row["t"])
    c["days"][d] = c["days"].get(d, 0) + 1
    c["days"] = dict(sorted(c["days"].items())[-14:])
    stamp = _item_time(item, row["job"])
    if stamp is None and c.get("private") and c.get("fixed_at") and row.get("via") == "jobs_check":
        # S825: jobs_check repeats a private job's last failure too, but its text stays on the
        # host, so read the run time from that job's own ledger row. stockscorecard (weekly,
        # fixed 12-19) counted as "came back" every day until its next run. Only for jobs_check's
        # repeats: the job's own message can arrive before its ledger row does.
        led = _ledger(row["source"], cache).get(row["job"])
        if isinstance(led, dict) and led.get("ok") is False:
            stamp = _epoch(led.get("last_run"))
    # S685: Skywarden reports an incident until the unit's next good run (case-f4,
    # 11-25: fixed 15:23, its 15:30 summary repeated the 04:40 failure). Inside the
    # fix's verification window a Skywarden repeat is the old failure; after it, a
    # repeat is a regression. Faster sources (jobs_check, the job itself) still count.
    lag = c.get("verify_after_h", VERIFY_H) * 3600 if row["source"] == "skywarden" else 0
    if (c["status"] in ("fixed", "verified") and c.get("fixed_at") and row["t"] > c["fixed_at"] + lag
            and (stamp is None or stamp > c["fixed_at"])):
        # S621: jobs_check repeats a job's last failure until its next success, so an
        # item stamped before the fix is the old failure again, not a regression.
        # Buddy (11-11): no message for something we can still correct. The fixer
        # takes regressed cases first; only a needs-buddy case messages him.
        c["status"] = "regressed"
        note = f"came back after the fix ({c.get('commit') or 'no commit'})"
        if k:
            # S707: case-vendor came back on 12-03 still titled "Vendor-mail reminders:
            # none open" and sat in the fixer's queue; a vendor reminder is Buddy's call.
            c["title"] = k["title"]
            if k["status"] == "needs-buddy":
                c["status"] = "needs-buddy"
                note += "; Buddy's call, no new message"
        c["history"].append({"t": now, "status": c["status"], "note": note})
    return c


def read_client_traces(days=CLIENT_DAYS, failed=None):
    """Client requests of the last `days` on both boxes (metadata and subjects only).
    A box that cannot be read adds nothing; its outbox source alarm covers that.
    S722: a caller that must say so passes a list; unread boxes are named in it."""
    cmd = f"client_request_trace.py report --json --days {days}"
    out = []
    for box, argv in (("CIRRUS", [sys.executable] + cmd.split()),
                      ("CUMULUS1", SSH + ["-n", C1, "cd cirrus-digest && .venv/bin/python3 " + cmd])):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=90, cwd=HERE)
            if r.returncode != 0:
                raise RuntimeError(r.returncode)
            out += [t for t in json.loads(r.stdout or "[]") if isinstance(t, dict)]
        except Exception:  # noqa: BLE001
            if failed is not None:
                failed.append(box)
    return out


def client_waits(cases, traces, now, notices):
    """S696: one needs-buddy case per client request unanswered CLIENT_WAIT_H after it
    arrived; it is set verified when that box's trace shows an answer."""
    rows = []
    for t in traces:
        try:
            rows.append((time.mktime(time.strptime(t["arrived"], "%a %Y-%m-%d %H:%M")), t))
        except (KeyError, TypeError, ValueError):
            continue
    latest = {}
    for arrived, t in rows:
        k = (t.get("host"), t.get("client"))
        latest[k] = max(latest.get(k, 0), arrived)
    for arrived, t in rows:
        cid = "tw-client-" + hashlib.sha1(f"{t.get('host')}|{t.get('id')}".encode()).hexdigest()[:10]
        c = cases.get(cid)
        by = str(t.get("answered_by") or "")
        # Only the fixed progress-check question went out ("nobody yet"): no answer until the
        # client writes again, as in client_research_agent.alerts (S679).
        question_only = by.startswith("nobody") and latest[(t.get("host"), t.get("client"))] == arrived
        if not question_only and (t.get("state") in CLIENT_DONE or by):
            if c and c["status"] != "verified":
                note = "the client wrote again" if by.startswith("nobody") else "answered: " + (by or t["state"])
                c.update(status="verified", fixed_at=now)
                c["history"].append({"t": now, "status": "verified", "note": note[:200]})
            continue
        if c or now - arrived < CLIENT_WAIT_H * 3600:
            continue
        text = (f"Client email unanswered for {int((now - arrived) // 3600)} h: {t.get('client')}, "
                f"\"{t.get('subject')}\" (arrived {t['arrived']} on {t.get('host')}). Now: {t.get('state')}, "
                f"{_clip(str(t.get('next_action') or ''), 90)}. No automated route is answering it; "
                "answer it from a Cowork session (client-email skill).")
        cases[cid] = {
            "id": cid, "source": "cumulus1" if t.get("host") == "CUMULUS1" else "cirrus",
            "job": "client_request", "private": False, "title": _clip(text, 120), "sample": text[:500],
            "first": now, "last": now, "count": 1, "days": {_day(now): 1}, "status": "needs-buddy",
            "explanation": "From the box's client_request_trace: no verified reply and no worker owns it.",
            "fixed_at": None,
            "history": [{"t": now, "status": "needs-buddy", "note": f"unanswered past {CLIENT_WAIT_H} h"}]}
        if t.get("alerted"):   # S701: one alert per request; the research agent already sent it
            cases[cid]["history"][-1]["note"] += "; Buddy already had its alert, no second message"
            continue
        notices.append(f"Needs you, could not be corrected: {text} [{cid}]")


def read_open_tickets():
    """{box: rows, or None when that box could not be read}. client_watch sets the age."""
    out = {}
    for box, argv in (("cirrus", [sys.executable, "client_watch.py", "--open-tickets"]),
                      ("cumulus1", SSH + ["-n", C1, "cd cirrus-digest && .venv/bin/python3 "
                                          "client_watch.py --open-tickets"])):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=90, cwd=HERE)
            rows = json.loads(r.stdout) if r.returncode == 0 else None
            out[box] = rows if isinstance(rows, list) else None
        except Exception:  # noqa: BLE001 -- unread is reported, never an empty queue
            out[box] = None
    return out


def ticket_waits(cases, tickets, now):
    """S814: one waiting case per open request ticket, closed when the ticket closes."""
    for box, rows in tickets.items():
        if rows is None:
            continue
        still_open = set()
        for t in rows:
            cid = "tw-ticket-" + hashlib.sha1(f"{box}|{t['id']}".encode()).hexdigest()[:10]
            still_open.add(cid)
            c = cases.get(cid)
            if c is None:
                req = f"{box.upper()}|{t.get('request')}"
                client = cases.get("tw-client-" + hashlib.sha1(req.encode()).hexdigest()[:10])
                if client and client["status"] != "verified":
                    continue                     # that request already has its own case
                c = cases[cid] = {
                    "id": cid, "source": box, "job": "request_ticket", "private": False,
                    "first": now, "count": 1, "status": "new", "fixed_at": None, "history": [],
                    "explanation": "From the box's ticket queue. Nothing builds a request ticket "
                                   "automatically: do the work in a session, reply, then close it "
                                   "with dev_loop.py --ticket-update."}
            if c["status"] in ("new", "fixed", "verified"):
                again = "; still open in the queue" if c["history"] else ""
                c.update(status="explained", fixed_at=None)
                c["history"].append({"t": now, "status": "explained",
                                     "note": f"{WAITING_NOTE} (request_ticket){again}"})
            elif session_held(c):
                continue                         # a session set it aside on purpose
            days = t.get("age_days") or 1
            c["title"] = (f"Request {t['id']} ({t.get('requester')}, {box}) open "
                          f"{days} day{'s' if days != 1 else ''}")
            c["sample"] = c["title"] + f", status {t.get('status')}. No automated job works on it."
            c.update(last=now, days={_day(now): 1})
        for c in cases.values():
            if (c["job"] == "request_ticket" and c["source"] == box and c["id"] not in still_open
                    and c["status"] != "verified"):
                c.update(status="verified", fixed_at=now)
                c["history"].append({"t": now, "status": "verified", "note": "the ticket was closed"})


def retire_quiet(cases, now):
    """S707: a case waiting for a session closes the same way. None ever left: the
    12-03 brief listed 101, 75 of them quiet for 3 to 13 days (the 11-26 DNS outage,
    one-off Skywarden sentences), so the live ones could not be seen."""
    for c in cases.values():
        waiting = waiting_for_session(c)
        if ((c["status"] == "needs-buddy" or waiting) and c["job"] != "client_request"
                and now - c["last"] >= QUIET_H * 3600):
            c.update(status="accepted", quiet_at=now, **({"quiet_from": "waiting"} if waiting else {}))
            c["history"].append({"t": now, "status": "accepted", "note": QUIET_NOTE})


def verify(cases, now):
    for c in cases.values():
        if (c["status"] == "fixed" and c.get("fixed_at")
                and now - c["fixed_at"] >= c.get("verify_after_h", VERIFY_H) * 3600):
            c["status"] = "verified"
            c["history"].append({"t": now, "status": "verified",
                                 "note": "no recurrence since the fix"})


def reconciliation_snapshots():
    """Job names, ok and last run time only; no notes. S825: every ledger row, so a
    jobs_check line can be closed by the job it names (jobs_check reads both ledgers whole)."""
    result = {}
    try:
        ledger = json.loads((Path(__file__).resolve().parent / 'logs/jobs-status.json').read_text())
        result['cirrus'] = {k: {f: v.get(f) for f in ('ok', 'last_run')}
                            for k, v in ledger.items() if isinstance(v, dict)}
    except (OSError, ValueError, TypeError):
        pass  # unreadable evidence cannot close a case
    script = ("import json; from pathlib import Path; "
              "d=json.loads((Path.home()/'cirrus-digest/logs/jobs-status.json').read_text()); "
              "print(json.dumps({k:{f:v.get(f) for f in ('ok','last_run')} "
              "for k,v in d.items() if isinstance(v,dict)}))")
    try:
        r = subprocess.run(SSH + [C1, 'python3 -'], input=script,
                           capture_output=True, text=True, timeout=20)
        if r.returncode == 0:
            result['cumulus1'] = json.loads(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return result


# ── one pass ─────────────────────────────────────────────────────────────────
def run_pass(readers=None, now=None, send=None, record=None, clients=None, tickets=None):
    """readers: {source: fn(cursor) -> rows}; clients: fn() -> client traces (S696);
    tickets: fn() -> open request tickets per box (S814).
    Returns (ok, summary)."""
    now = time.time() if now is None else now
    if disabled():
        return True, "disabled"
    production = readers is None
    readers = readers or {"cirrus": lambda c: read_cirrus(),
                          "cumulus1": lambda c: read_cumulus1(),
                          "skywarden": lambda c: read_skywarden(c.get("t") or now - 7 * 86400),
                          "nimbus": lambda c: read_nimbus()}
    with _Lock():
        state = _load("state.json", {})
        cases = _load("cases.json", {})
        cursors = state.setdefault("cursors", {})
        health = state.setdefault("sources", {})
        cache, notices, events, counts = {}, [], [], {}
        for src in SOURCES:
            if src not in readers:
                continue
            cur = cursors.get(src) or ({"t": now - 7 * 86400} if src == "skywarden" else {})
            h = health.setdefault(src, {})
            try:
                fresh = new_rows(readers[src](cur), cur)
            except Exception as e:  # noqa: BLE001 -- recorded, cursor kept
                h["err"] = type(e).__name__ + (f": {e}"[:80] if str(e) else "")
                if not h.get("err_since"):       # a cleared source holds None, not no key
                    h["err_since"] = now
                continue
            h.update({"ok_at": now, "err": None, "err_since": None})
            for row in fresh:
                kind, items = classify(row)
                counts[kind] = counts.get(kind, 0) + 1
                for cid, item, *name in items:
                    touch_case(cases, cid, dict(row, job=name[0], via=row["job"]) if name else row,
                               item, now, cache, notices)
                if row.get("ok") is False and src != "nimbus":
                    # S624: CUMULUS1's bot hung from 11-14 ~11:00; its warnings never
                    # reached Buddy and nothing noticed. A lost send is itself a case.
                    touch_case(cases, "tw-send-" + src, dict(row, job="telegram_send"),
                               f"Telegram send failed on {src} ({row['job']}); Buddy did not get it",
                               now, cache, notices)
                ev = {"t": row["t"], "src": src, "job": row["job"], "kind": kind,
                      "cases": [it[0] for it in items]}
                if row.get("held"):              # S685: Buddy did not get this one
                    ev["held"] = True
                    if not items and not kind.startswith("private"):
                        ev["line"] = _clip(" ".join(row["text"].split()), 110)
                if src == "skywarden" and kind in ("info", "warning"):
                    # S685: the brief lists Skywarden's latest pass, which no longer
                    # reaches Buddy as a Telegram while held.
                    state["skywarden_latest"] = {
                        "t": row["t"], "held": bool(row.get("held")), "cases": len(items),
                        "text": _clip(" ".join(row["text"].split()), 300)}
                if kind == "off":                # the forwarder sends one row per batch
                    m = re.search(r"paused (\d+)x", row["text"])
                    ev["n"] = int(m.group(1)) if m else 1
                events.append(ev)
                if row["source"] in ("cirrus", "cumulus1") and row["job"] != "telewarden":
                    h["last_row"] = max(h.get("last_row") or 0, row["t"])
            cursors[src] = advance(cur, fresh)
        if production or clients is not None:
            client_waits(cases, (clients or read_client_traces)(), now, notices)
        if production or tickets is not None:
            found = (tickets or read_open_tickets)()
            for box, rows in found.items():
                h = health.setdefault(box + " tickets", {})
                if rows is None:
                    h.update(err="request tickets unreadable", err_since=h.get("err_since") or now)
                else:
                    h.update(ok_at=now, err=None, err_since=None)
            ticket_waits(cases, found, now)
        if production:
            from telewarden_reconcile import apply
            apply(cases, reconciliation_snapshots(), now, _epoch, held=session_held)
        verify(cases, now)
        retire_quiet(cases, now)
        _append("events.jsonl", events)
        _save("cases.json", cases)
        state["last_pass"] = now
        _save("state.json", state)
    if production:
        renew_leases(health, now)
    for n in notices:
        notify(n, send=send, now=now, capped="[tw-client-" not in n)
    maybe_weekly(now, send=send,
                 traces=(lambda failed: read_client_traces(WEEKLY_TRACE_DAYS, failed)) if production else None)
    bad = [s for s, h in health.items()
           if h.get("err_since") and now - h["err_since"] > SOURCE_ALARM_H * 3600]
    summary = (f"{sum(counts.values())} new row(s) "
               + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
               + (f"; source down >{SOURCE_ALARM_H}h: {', '.join(bad)}" if bad else ""))
    if record:
        record(not bad, summary[:200])
    return not bad, summary


# ── S685 gate lease ─────────────────────────────────────────────────────────
# telegram_outbox.hold() holds a monitor job's message only while this lease is
# fresh on its host, so a stopped or failing Telewarden lets every message
# through again (fail-open). Renewed only after a pass has read and saved.
LEASE = "logs/telewarden-lease"


def renew_leases(health, now):
    if (health.get("skywarden") or {}).get("ok_at") == now:
        try:                                     # S685: Skywarden's summary gate
            subprocess.run(SSH + [C1] + SKY, input=_SKY_LEASE, capture_output=True,
                           text=True, timeout=30)
        except Exception:                        # noqa: BLE001 -- a lapsed lease sends
            pass
    for src in ("cirrus", "cumulus1"):
        if (health.get(src) or {}).get("ok_at") != now:
            continue                             # not read this pass: let it lapse
        try:
            if src == "cirrus":
                (HERE / LEASE).touch()
            else:
                subprocess.run(SSH + ["-n", C1, f"touch cirrus-digest/{LEASE}"],
                               capture_output=True, timeout=30)
        except Exception:                        # noqa: BLE001 -- a lapsed lease sends
            pass


def held_lines(now, hours=24):
    """Rows the gate held in the last day: (n held, n into cases, {job: n}, notices)."""
    n = cased = 0
    jobs, notes = {}, []
    for line in reversed(_tail_local(base() / "events.jsonl").splitlines()[-5000:]):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("t", 0) < now - hours * 3600:
            break
        if not ev.get("held"):
            continue
        n += 1
        cased += bool(ev.get("cases"))
        jobs[ev.get("job", "?")] = jobs.get(ev.get("job", "?"), 0) + 1
        if ev.get("line"):
            notes.append(ev["line"])
    return n, cased, jobs, notes


# ── outputs ──────────────────────────────────────────────────────────────────
def _created(c):
    """When Telewarden opened the case (rows may be older than Telewarden)."""
    return c["history"][0]["t"] if c.get("history") else c["first"]


def log_change(text, now=None):
    """An improvement not tied to one case, for the weekly recap."""
    now = time.time() if now is None else now
    with _Lock():
        _append("changes.jsonl", [{"t": now, "text": str(text)[:300]}])


def _last_boundary(now):
    d = datetime.fromtimestamp(now)
    b = (d.replace(hour=WEEKLY_HOUR, minute=0, second=0, microsecond=0)
         - timedelta(days=(d.weekday() - WEEKLY_DAY) % 7))
    if b > d:
        b -= timedelta(days=7)
    return b.timestamp()


# S722 (Buddy 12-08, "Yes, add it"): the weekly count of why client requests went to a
# person. A reason that keeps coming back is a candidate for a new capability.
HANDOFF_WORDS = {
    "attachment_requires_file_worker": "File attached",
    "mime_unavailable": "Original email could not be found",
    "mime_unreadable": "Original email could not be read",
    "mime_too_large": "Original email too large to check",
    "media_requires_video_or_audio_worker": "Asked for video or audio",
    "research_stuck": "Research agent could not answer",
    "document_build": "Document to build from a file",
    "worker_unavailable": "No worker for that kind of request",
    "other": "Other",
}
HANDOFF_REPEAT = 3
WEEKLY_TRACE_DAYS = 8                    # a week plus a margin; handoff_lines keeps the week


def handoff_lines(traces, since, now, unread=()):
    """Codes and counts only: no subjects, client names or reasons in free text."""
    counts, drafts = {}, {}
    for t in traces:
        try:
            arrived = time.mktime(time.strptime(t["arrived"], "%a %Y-%m-%d %H:%M"))
        except (KeyError, TypeError, ValueError):
            continue
        code = t.get("handoff")
        if not code or not since <= arrived <= now:
            continue
        counts[code] = counts.get(code, 0) + 1
        if t.get("attachment_shadow"):
            k = "written" if t["attachment_shadow"] == "drafted" else "not written"
            drafts[k] = drafts.get(k, 0) + 1
    out = []
    if counts:
        out.append(f"\nHanded to a person ({sum(counts.values())}):")
        for code, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            words = HANDOFF_WORDS.get(code, code.replace("_", " "))
            out.append(f"- {words}: {n}" + (" (keeps coming back: worth building for)" if n >= HANDOFF_REPEAT else ""))
        if drafts:
            out.append("- Local file drafts, shadow mode: "
                       + ", ".join(f"{n} {k}" for k, n in sorted(drafts.items(), reverse=True)))
    if unread:
        out.append(f"\nHand-off count incomplete: could not read {', '.join(unread)}.")
    return out


def weekly_text(since, now, traces=None, unread=()):
    """traces: client request traces for the hand-off count (S722); None leaves it out."""
    cases = _load("cases.json", {})
    fixed, accepted, quiet = [], [], []
    for c in cases.values():
        for h in c.get("history", []):
            if since <= h["t"] <= now and h["status"] == "fixed":
                fixed.append((c, h))
            elif since <= h["t"] <= now and h["status"] == "accepted":
                (quiet if h.get("note") == QUIET_NOTE else accepted).append((c, h))
    changes = []
    try:
        for line in (base() / "changes.jsonl").read_text().splitlines():
            e = json.loads(line)
            if since <= e.get("t", 0) <= now:
                changes.append(e)
    except (FileNotFoundError, ValueError):
        pass
    needs = [c for c in cases.values() if c["status"] == "needs-buddy"]
    busy = [c for c in cases.values() if c["status"] in OPEN + ("fixing",)]
    span = (f"{time.strftime('%b %d', time.localtime(since))} - "
            f"{time.strftime('%b %d', time.localtime(now))}")
    out = [f"Weekly recap, {span}"]
    state_word = {"verified": "confirmed", "fixed": "waiting for its next run",
                  "regressed": "came back, fixer on it"}
    if fixed:
        out.append(f"\nCorrected ({len(fixed)}):")
        # S707: one fix can close many cases with the same note (10 renewal cases
        # on 12-03); a bulk closure is said once with a count. A few cases that
        # share a short note ("patched") may be unrelated, so they keep a line each.
        groups = {}
        for c, h in fixed:
            groups.setdefault(h.get("note", ""), []).append(c)
        for note, cs in groups.items():
            for c in (cs[:1] if len(cs) > 3 else cs):
                also = f" and {len(cs) - 1} similar" if len(cs) > 3 else ""
                out.append(f"- {_clip(c['title'], 80)}{also}: {_clip(note, 160)}"
                           f" ({state_word.get(c['status'], c['status'])})")
    if changes:
        out.append(f"\nImproved ({len(changes)}):")
        out += [f"- {e['text'][:200]}" for e in changes]
    # S707: a cleanup can close 90 cases in a week; Buddy listens to this, so the
    # closed lists show the newest few and a count.
    more = lambda lst: [f"- and {len(lst) - RECAP_MAX} more"] if len(lst) > RECAP_MAX else []
    if accepted:
        accepted.sort(key=lambda x: -x[0]["last"])
        out.append(f"\nClosed as by design ({len(accepted)}):")
        out += [f"- {_clip(c['title'], 80)}: {_clip(h.get('note', ''), 120)}"
                for c, h in accepted[:RECAP_MAX]] + more(accepted)
    if quiet:
        quiet.sort(key=lambda x: -x[0]["last"])
        out.append(f"\nWent quiet, closed until it comes back ({len(quiet)}):")
        out += [f"- {_clip(c['title'], 80)}" for c, h in quiet[:RECAP_MAX]] + more(quiet)
    if traces is not None:
        out += handoff_lines(traces, since, now, unread)
    if needs:
        out.append(f"\nStill needs you ({len(needs)}):")
        out += [f"- {_clip(c['title'], 80)}" for c in needs]
    if not (fixed or changes or accepted or quiet):
        out.append("\nQuiet week: nothing needed correcting.")
    out.append(f"\n{len(busy)} case(s) still being worked on.")
    return "\n".join(out)


def maybe_weekly(now, send=None, traces=None):
    """Send the recap once per week, after Sunday 18:00. A failed send retries
    on the next pass; the first ever pass only sets the starting point.
    traces: fn(failed) -> client traces, called only when the recap is due (S722)."""
    with _Lock():
        state = _load("state.json", {})
        last = state.get("weekly_sent")
        if last is None:
            state["weekly_sent"] = now
            _save("state.json", state)
            return False
        if last >= _last_boundary(now):
            return False
    unread = []
    text = weekly_text(last, now, traces(unread) if traces else None, unread)
    if not notify(text, send=send, now=now, limit=3800):
        return False
    with _Lock():
        state = _load("state.json", {})
        state["weekly_sent"] = now
        _save("state.json", state)
    return True


def _parts(text, limit):
    """Split at line breaks into pieces of at most limit chars; nothing is dropped."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + 1 + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    return parts + ([cur] if cur else [])


def notify(text, send=None, now=None, limit=1500, capped=True):
    """One notice to Buddy, capped per day. Returns True if every part was sent.
    S697: a waiting client's notice (capped=False) is counted but never dropped by the cap.
    S664: a notice longer than limit goes in numbered parts. It was cut off with
    "(truncated; full text on CIRRUS)", and the 11-16 recap lost its last items."""
    now = time.time() if now is None else now
    if disabled():
        return False
    with _Lock():
        state = _load("state.json", {})
        sent = state.setdefault("notified", {})
        day = _day(now)
        if capped and sent.get(day, 0) >= NOTIFY_PER_DAY:
            return False
        sent[day] = sent.get(day, 0) + 1
        state["notified"] = dict(sorted(sent.items())[-7:])
        _save("state.json", state)
    if send is None:
        import vendor_mail_watch
        send = vendor_mail_watch.telegram
    parts = _parts(text, limit)
    for i, part in enumerate(parts, 1):
        head = "🛡 Telewarden" + (f" ({i}/{len(parts)})" if len(parts) > 1 else "") + ": "
        if not send(head + part):
            return False                 # stop: later parts never arrive out of order
    return bool(parts)


def brief_lines(now=None):
    """(lines, attention) for morning_brief.py. Never raises on missing state."""
    now = time.time() if now is None else now
    state = _load("state.json", {})
    cases = _load("cases.json", {})
    lines, att = [], []
    if disabled():
        lines.append("• ⏸ Telewarden is switched off (logs/telewarden/disabled)")
        return lines, att
    last = state.get("last_pass")
    if not last or now - last > 3600:
        msg = ("never ran" if not last else
               f"last pass {int((now - last) // 3600)}h ago")
        lines.append(f"• ⚠️ Telewarden {msg}")
        att.append(f"Telewarden {msg}")
    for src, h in sorted(state.get("sources", {}).items()):
        if h.get("err_since") and now - h["err_since"] > SOURCE_ALARM_H * 3600:
            lines.append(f"• ⚠️ cannot read {src} since "
                         f"{time.strftime('%m-%d %H:%M', time.localtime(h['err_since']))}: {h.get('err')}")
            att.append(f"Telewarden cannot read {src}")
        if src in ("cirrus", "cumulus1") and h.get("last_row") and now - h["last_row"] > SILENT_H * 3600:
            lines.append(f"• ⚠️ no Telegram copies from {src} in {SILENT_H}h (copy stopped?)")
            att.append(f"no Telegram copies from {src} in {SILENT_H}h")
    # Buddy (11-11): "Notify me only if it can't be correct." Corrections are not
    # news; they go in Sunday's weekly recap. The brief shows what needs him, and
    # a case open far past the fixer's 24-hour target (the fixer is stuck, which
    # it cannot report itself).
    def names(sel, n=4):
        return "; ".join(f"{_clip(c['title'], 70)} [{c['id']}]" for c in sel[:n]) + (
            f" (+{len(sel) - n} more)" if len(sel) > n else "")

    vals = list(cases.values())
    needs = sorted((c for c in vals if c["status"] == "needs-buddy"), key=lambda c: -c["last"])
    if needs:
        lines.append(f"• Needs you ({len(needs)}): {names(needs)}")
        att.append(f"Telewarden: {len(needs)} decision(s) need you")
    busy = [c for c in vals if c["status"] in OPEN + ("fixing",)]
    from telewarden_reconcile import active as workflow_active
    routed = [c for c in busy if workflow_active(c, now)]
    if routed:
        lines.append(f"• Existing renewal workflow following up ({len(routed)}); no duplicate runs: {names(routed)}")
    busy = [c for c in busy if not workflow_active(c, now)]
    waiting = sorted((c for c in busy if waiting_for_session(c)), key=lambda c: -c["last"])
    held = sorted((c for c in busy if session_held(c)), key=lambda c: -c["last"])
    busy = [c for c in busy if not waiting_for_session(c) and not session_held(c)]
    if waiting:
        lines.append(f"• Waiting for a session ({len(waiting)}), outside the fixer's scope; no message "
                     f"unless one is still happening after {WAIT_H // 24} days: {names(waiting)}")
    if held:
        lines.append(f"• Explained by a session, set aside until it happens again ({len(held)}): "
                     f"{names(held)}")
    stuck = sorted((c for c in busy if now - _created(c) > STUCK_H * 3600), key=_created)
    if stuck:
        lines.append(f"• ⚠️ {len(stuck)} case(s) open over {STUCK_H // 24} days, so the fixer "
                     f"may be stuck: {names(stuck)}")
        att.append(f"Telewarden: {len(stuck)} case(s) open over {STUCK_H // 24} days")
    n, cased, jobs, notes = held_lines(now)
    if n:
        lines.append(f"• Held instead of a Telegram (24h): {n}, {cased} into cases, "
                     f"{n - cased} notices ("
                     + ", ".join(f"{j} {k}" for j, k in sorted(jobs.items(), key=lambda x: -x[1]))
                     + ")" + ("; latest: " + " / ".join(notes[:3]) if notes else ""))
    sky = state.get("skywarden_latest")
    if sky:
        when = time.strftime("%m-%d %H:%M", time.localtime(sky["t"]))
        if now - sky["t"] > SILENT_H * 3600:
            lines.append(f"• ⚠️ no Skywarden pass summary since {when} (it reviews daily at 10:00)")
            att.append(f"no Skywarden summary in {SILENT_H}h")
        else:
            lines.append(f"• Skywarden's latest pass ({when}, "
                         + ("held, not sent" if sky.get("held") else "sent to you")
                         + f", {sky.get('cases', 0)} finding(s) into cases): {sky['text']}")
    lines.append(f"• {len(busy)} case(s) being handled automatically; corrections go in "
                 f"Sunday's weekly recap" if busy else
                 "• Nothing open; corrections go in Sunday's weekly recap")
    # A sleeping Mac is silent by design; a Mac whose heartbeat is pinging CIRRUS
    # while the forwarder is not means the forwarder itself has stopped.
    nim = state.get("nimbus_alive")
    try:
        mac = json.loads(Path(HEARTBEATS or HERE / "logs" / "heartbeats.json").read_text())["macbook"]
        mac_t = _epoch(mac.get("ts"))
        if (mac.get("status") == "ok" and mac_t and now - mac_t < 3600
                and (not nim or now - nim > 2 * 3600)):
            lines.append("• ⚠️ Nimbus forwarder silent while the MacBook is up")
            att.append("Nimbus forwarder silent while the MacBook is up")
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return lines, att


def session_held(c):
    """Explained by a session (not the watcher or the repair worker) and not seen
    since. The repair worker leaves these alone (S623), so they are not stuck: the
    12-03 brief listed four of its five 'fixer may be stuck' cases this way (S707)."""
    last = (c.get("history") or [{}])[-1]
    note = last.get("note", "")
    return (c["status"] == "explained" and note != "first seen"
            and not note.startswith("CIRRUS repair worker") and c.get("last", 0) <= last.get("t", 0))


def waiting_for_session(c):
    """Set aside by the repair worker for a session (S663), until its status changes."""
    last = (c.get("history") or [{}])[-1]
    return c["status"] == "explained" and last.get("note", "").startswith(WAITING_NOTE)


def open_cases():
    cases = _load("cases.json", {})
    return sorted((c for c in cases.values() if c["status"] in OPEN + ("fixing",)),
                  key=lambda c: (c["status"] != "regressed", -c["last"]))


def set_status(cid, status, note, commit=None, undo=None, verify_after=None, now=None,
               send=None, owner=None):
    """Moving a case to needs-buddy is the one thing that messages Buddy
    (Buddy, 11-11): it means the fixer cannot correct it."""
    now = time.time() if now is None else now
    if disabled():
        raise SystemExit("telewarden is switched off")
    if status not in SETTABLE:
        raise SystemExit(f"status must be one of {', '.join(SETTABLE)}")
    if status == "fixed" and not (commit and undo):
        raise SystemExit("a fix needs --commit (or 'none') and --undo")
    with _Lock():
        cases = _load("cases.json", {})
        c = cases.get(cid)
        if c is None:
            raise SystemExit(f"no case {cid}")
        lease = c.get('worker_lease', {})
        if lease.get('owner') and lease.get('owner') != owner and lease.get('until', 0) > now:
            raise SystemExit('case is owned by the CIRRUS repair worker')
        if status == 'fixing' and owner is None and (base() / 'server-worker-enabled').exists():
            raise SystemExit('repair ownership moved to CIRRUS; desktop claim refused')
        was = c["status"]
        c["status"] = status
        if owner and lease.get('owner') == owner:
            c.pop('worker_lease', None)
        if status == "fixed":
            c.update({"fixed_at": now, "commit": commit, "undo": undo})
            if verify_after:
                c["verify_after_h"] = float(verify_after)
        c["history"].append({"t": now, "status": status, "note": note[:500],
                             **({"commit": commit} if commit else {})})
        _save("cases.json", cases)
    if status == "fixed":
        mark_job_handled(c, note, cid)
    if status == "needs-buddy" and was != "needs-buddy":
        notify(f"Needs you, could not be corrected: {_clip(c.get('sample') or c['title'], 500)} "
               f"[{cid}]. {_clip(note, 600)}",
               send=send, now=now)
    return c


JOB_LINE_RE = re.compile(r"^\u26a0\ufe0f?\s*([a-z0-9_]+)( \(CUMULUS\))?: ")


def mark_job_handled(c, note, cid, run=subprocess.run):
    """S724 (Buddy 12-08): a fixed jobs_check case also marks that job's failed
    ledger row handled, so the morning list stops repeating a failure that was
    dealt with (stratusreview showed FAILED for 23 days after its fix). The
    job's next real run replaces the mark and an overdue job still alerts
    (job_status.acknowledge). Best effort: a miss leaves the row as it was."""
    m = JOB_LINE_RE.match(c.get("title") or "") if c.get("job") == "jobs_check" else None
    why = f"Telewarden {cid} fixed: {note}"[:160]
    try:
        if m:
            name, remote = m.group(1), bool(m.group(2))
        else:
            # S724 12-09: private-job cases carry the ledger job name itself
            # (personalopinion, intake); their titles hide the text on the host.
            import job_status
            name = c.get("job") or ""
            if name not in job_status.CADENCE_H:
                return False
            remote = name in job_status.REMOTE_JOBS
        if remote:
            import shlex
            r = run(["ssh", "-o", "BatchMode=yes", "cumulus1",
                     "cd ~/cirrus-digest && .venv/bin/python job_status.py --handled "
                     + shlex.quote(name) + " " + shlex.quote(why)],
                    capture_output=True, timeout=60)
            return r.returncode == 0
        import job_status
        return bool(job_status.acknowledge(name, why))
    except Exception:  # noqa: BLE001
        return False


def ingest_nimbus(text, now=None):
    """Rows from the MacBook forwarder, deduplicated by their id."""
    now = time.time() if now is None else now
    rows, alive = [], None
    with _Lock():
        state = _load("state.json", {})
        seen = state.get("nimbus_ids", [])
        known = set(seen)
        for line in text.splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            rid = str(r.get("id") or "")
            if not rid or rid in known:
                continue
            known.add(rid)
            seen.append(rid)
            if r.get("kind") == "alive":
                alive = max(alive or 0, float(r.get("t") or now))
                continue
            rows.append({"t": float(r.get("t") or now), "host": "macbook",
                         "job": str(r.get("label") or r.get("kind") or "nimbus")[:60],
                         "kind": r.get("kind"), "ok": False,
                         "text": str(r.get("text") or "")[:600]})
        _append("nimbus-outbox.jsonl", rows)
        state["nimbus_ids"] = seen[-5000:]
        if alive:
            state["nimbus_alive"] = max(alive, state.get("nimbus_alive") or 0)
        _save("state.json", state)
    return len(rows)


# ── selftest ─────────────────────────────────────────────────────────────────
def selftest():
    import tempfile
    ok = True

    def check(name, cond):
        nonlocal ok
        ok &= bool(cond)
        print(("PASS " if cond else "FAIL ") + name)

    old = os.environ.get("TELEWARDEN_DIR")
    # S825 (T32): on a host this read the live job ledger, and its "fixed" step marked the real
    # failed stockscorecard row handled. No fixture here may reach a live ledger.
    live = {k: globals()[k] for k in ("_ledger", "mark_job_handled")}
    globals()["_ledger"] = lambda source, cache: cache.get(source, {})
    marked = []
    globals()["mark_job_handled"] = lambda c, note, cid: marked.append(cid)
    with tempfile.TemporaryDirectory() as td:
        os.environ["TELEWARDEN_DIR"] = td
        try:
            T = 1_800_000_000.0
            def row(job, text, t, src="cirrus"):
                line = json.dumps({"ts": t, "job": job, "text": text})
                return {"t": t, "rid": _rid(line + src), "source": src, "job": job,
                        "ok": True, "kind": None, "text": text}
            feed = {"cirrus": [], "cumulus1": [], "skywarden": [], "nimbus": []}
            readers = {s: (lambda c, s=s: list(feed[s])) for s in feed}
            sent = []
            send = lambda m: sent.append(m) or True
            recs = []
            record = lambda ok_, note: recs.append(ok_)

            feed["cirrus"] = [
                row("renewal_recovery", "Renewal recovery: x is unavailable or its missed-run attempt has not completed.", T),
                row("jobs_check", "Jobs\n⚠️ stockscorecard: FAILED 11-07 ValueError\n✅ billsnow ok\n⚠️ stratusreview failed, handled", T + 1),
                row("morning_brief", "⚠️ Needs a look: everything failed", T + 2),
                row("stock_schedule", "Sell 10 shares of X", T + 3),
                row("stock_schedule", "stock job FAILED to fetch holdings", T + 4),
                row("telewarden", "🛡 Telewarden: fixed", T + 5),
                row("telewarden_worker", "🛡 Telewarden: Needs you, could not be corrected: ⚠️ x FAILED", T + 5.5),
                row("environment_scan", "New model id seen", T + 6)]
            okp, summ = run_pass(readers, now=T + 10, send=send, record=record)
            cases = _load("cases.json", {})
            check("pass ok and recorded", okp and recs == [True])
            check("known Case 1 matched", "case-1" in cases and cases["case-1"]["status"] == "explained")
            jc = [c for c in cases.values() if c["job"] == "jobs_check"]
            check("digest split into line cases (2 warning lines, ok line ignored)",
                  len(jc) == 1 and "stratusreview" in jc[0]["sample"])
            ps = [c for c in cases.values() if c["job"] == "stockscorecard"]
            check("S685: a digest line about a private job is its own case, no text kept",
                  len(ps) == 1 and ps[0]["private"] and ps[0]["sample"] == ""
                  and "ValueError" not in json.dumps(ps[0]))
            check("brief, own and info rows make no case",
                  not [c for c in cases.values() if c["job"] in ("morning_brief", "telewarden", "telewarden_worker", "environment_scan")])
            pv = [c for c in cases.values() if c["job"] == "stock_schedule"]
            check("private warning: one case, no text stored",
                  len(pv) == 1 and pv[0]["sample"] == "" and pv[0]["private"]
                  and "holdings" not in json.dumps(pv[0]).lower())
            check("private routine row makes no case", pv[0]["count"] == 1)

            okp, _ = run_pass(readers, now=T + 20, send=send, record=record)
            check("same rows again: no double count", _load("cases.json", {})["case-1"]["count"] == 1)

            feed["cirrus"].append(row("jobs_check", "Jobs\n⚠️ stockscorecard: FAILED 11-08 ValueError\n✅ a\n✅ b", T + 30))
            run_pass(readers, now=T + 40, send=send, record=record)
            sc = [c for c in _load("cases.json", {}).values() if "stockscorecard" in c["title"]]
            check("repeat with a new date joins the same case", len(sc) == 1 and sc[0]["count"] == 2)

            # S685 gate: held rows are cases or notices like any copy, flagged held
            feed["cirrus"].append(dict(row("model_health", "🩺 NEW: a provider shipped gemini-9", T + 31), held=True))
            feed["cirrus"].append(dict(row("jobs_check", "Jobs\n⚠️ shoredigest: 2026-11-06T08:36 FAILED — ValueError\n✅ a", T + 32), held=True))
            run_pass(readers, now=T + 41, send=send, record=record)
            n, cased, jobs, notes = held_lines(T + 41)
            check("held rows are counted: one into a case, one notice with its line",
                  n == 2 and cased == 1 and jobs == {"model_health": 1, "jobs_check": 1}
                  and notes and "gemini-9" in notes[0])
            bl, _ = brief_lines(now=T + 41)
            check("the brief says what was held instead of sent",
                  any(l.startswith("• Held instead of a Telegram (24h): 2, 1 into cases") for l in bl))
            check("injected readers never renew a real lease", not (HERE / LEASE).exists()
                  or (HERE / LEASE).stat().st_mtime < time.time() - 5)

            feed["cumulus1"] = [row("foundation_renewal",
                                    "Approvals expire Thu 04:47: review the renewal packet", T + 50, "cumulus1")]
            def boom(c):
                raise RuntimeError("down")
            r2 = dict(readers, skywarden=boom)
            before = _load("state.json", {})["cursors"].get("skywarden")
            run_pass(r2, now=T + 60, send=send, record=record)
            st = _load("state.json", {})
            check("failed source keeps its cursor and is recorded",
                  st["sources"]["skywarden"]["err"] and st["cursors"].get("skywarden") == before)
            check("the other sources still advance",
                  "case-r1" in _load("cases.json", {}))
            okp, _ = run_pass(r2, now=T + 60 + 2 * 3600, send=send, record=record)
            check("source down >1h fails the pass", okp is False and recs[-1] is False)
            check("brief flags the down source",
                  any("skywarden" in x for x in brief_lines(now=T + 60 + 2 * 3600)[1]))
            readers["nimbus"] = lambda c: read_nimbus()

            cid = sc[0]["id"]
            try:
                set_status(cid, "fixed", "patched", now=T + 100)
                check("fixed without commit refused", False)
            except SystemExit:
                check("fixed without commit refused", True)
            set_status(cid, "fixed", "patched", commit="abc1234", undo="git revert abc1234", now=T + 100)
            run_pass(readers, now=T + 100 + 49 * 3600, send=send, record=record)
            check("fix with no recurrence becomes verified",
                  _load("cases.json", {})[cid]["status"] == "verified")
            feed["cirrus"].append(row("jobs_check", "Jobs\n⚠️ stockscorecard: FAILED 11-12 ValueError\n✅ a\n✅ b", T + 100 + 50 * 3600))
            run_pass(readers, now=T + 100 + 51 * 3600, send=send, record=record)
            check("recurrence after a fix: regressed, and no message (the fixer takes it)",
                  _load("cases.json", {})[cid]["status"] == "regressed" and sent == [])

            # S621: jobs_check repeats a weekly job's last failure until it next succeeds
            # (11-13: stockscorecard's 11-07 failure read as a regression of its fix).
            stale = time.strftime("%Y-%m-%dT%H:%M", time.localtime(T - 86400))
            fresh = time.strftime("%Y-%m-%dT%H:%M", time.localtime(T + 100 + 60 * 3600))
            wk_row = lambda stamp, t: row("jobs_check", f"Jobs\n⚠️ weeklyjob: {stamp} FAILED — ValueError\n✅ a\n✅ b", t)
            feed["cirrus"].append(wk_row(stale, T + 100 + 52 * 3600))
            run_pass(readers, now=T + 100 + 52 * 3600 + 1, send=send, record=record)
            wk = [c["id"] for c in _load("cases.json", {}).values() if "weeklyjob" in c["title"]]
            set_status(wk[0], "fixed", "patched", commit="abc1234", undo="git revert abc1234", now=T + 100 + 53 * 3600)
            feed["cirrus"].append(wk_row(stale, T + 100 + 54 * 3600))
            run_pass(readers, now=T + 100 + 54 * 3600 + 1, send=send, record=record)
            check("the old failure re-reported after a fix is not a regression",
                  len(wk) == 1 and _load("cases.json", {})[wk[0]]["status"] == "fixed")
            feed["cirrus"].append(wk_row(fresh, T + 100 + 61 * 3600))
            run_pass(readers, now=T + 100 + 61 * 3600 + 1, send=send, record=record)
            check("a failure stamped after the fix is a regression",
                  _load("cases.json", {})[wk[0]]["status"] == "regressed" and sent == [])
            check("only jobs_check's own run stamp counts, not a date elsewhere in the text",
                  _item_time(f"⚠️ x (CUMULUS): {stale} REVIEW NEEDED", "jobs_check") is not None
                  and _item_time(f"⚠️ x: failed reading {stale} data", "jobs_check") is None
                  and _item_time(f"⚠️ x: {stale} FAILED", "intake") is None)
            check("a zero count is not a warning, a real one beside it still is",
                  warning_items("Checked: open promises (clean, 0 overdue), intake health (UP)") == []
                  and warning_items("3 fixtures, 0 gate failure(s)") == []
                  and len(warning_items("0 overdue, 2 failed")) == 1
                  and len(warning_items("10 overdue")) == 1)
            check("S825: 'nothing newly overdue or failed' is an all-clear, a failure after it is not",
                  not sky_warning("timers: reviewed full list, nothing newly overdue or failed beyond the tracked incidents above.")
                  and sky_warning("timers: nothing newly overdue or failed; x.service failed at 05:30"))
            check("S825: a section heading is not a warning beside its items, a lone one is",
                  [i[:3] for i in warning_items("Models\n*errors (no change):*\n• registry overdue\n• x failed")]
                  == ["• r", "• x"]
                  and len(warning_items("Models\n*errors:*\nall listed\nfine")) == 1)
            check("S825: jobs_check's 'failed, handled' line is not a warning",
                  warning_items("Jobs\n☑️ environmentscan: 2026-12-24T06:49 failed, handled — 1st failed day\n✅ a ok") == []
                  and len(warning_items("Jobs\n☑️ a failed, handled\n⚠️ b: 2026-12-24T06:49 FAILED\n✅ c ok")) == 1)
            pc = {"tw-p": {"id": "tw-p", "source": "cirrus", "job": "stockscorecard", "private": True,
                           "status": "fixed", "fixed_at": T, "last": T, "count": 1, "days": {}, "history": []}}
            old_run = {"cirrus": {"stockscorecard": {"ok": False, "last_run": T - 60}}}
            for ran, want in ((T - 60, "fixed"), (T + 60, "regressed")):
                touch_case(pc, "tw-p", dict(row("stockscorecard", "", T + 9000), via="jobs_check"), "", T + 9000,
                           {"cirrus": {"stockscorecard": {"ok": False, "last_run": ran}}}, [])
                check(f"S825: a private job's failure {'before' if want == 'fixed' else 'after'} its fix is "
                      f"{'the old one repeated' if want == 'fixed' else 'a regression'}", pc["tw-p"]["status"] == want)
            pc["tw-p"]["status"] = "fixed"
            touch_case(pc, "tw-p", row("stockscorecard", "", T + 9100), "", T + 9100, old_run, [])
            check("S825: a private job's own new message after the fix is a regression, whatever its ledger says",
                  pc["tw-p"]["status"] == "regressed")
            check("'not stalled' is an all-clear, a real failure beside it still is",
                  warning_items("Checked COMPLETENESS alerts. billsnow: healthy, not stalled — real research runs") == []
                  and warning_items("billsnow: NOT actually stalled. ta") == []
                  and len(warning_items("billsnow: NOT actually stalled. tailscalereview: failed")) == 1)
            fp = ("billsnow: NOT a defect — verified. The \"ran clean but produced nothing 2x\" completeness "
                  "flag reads like a stalled job but is a quiet-season false positive — research pipeline is working.")
            check("S724: 'reads like a stalled job but is a false positive' is an all-clear, a failure beside it is not",
                  not sky_warning(fp) and warning_items(fp) == []
                  and sky_warning(fp + " Its last run exited 1 and failed.")
                  and sky_warning("billsnow: stalled for 9 days; the flag is not a false positive."))
            feed["cumulus1"] = [dict(row("bill_watch", "Approval watch: x lapses today", T + 160, "cumulus1"), ok=False)]
            feed["nimbus"] = [dict(row("skill-review", "skill-review ran", T + 161, "nimbus"), ok=False)]
            run_pass(dict(readers, nimbus=lambda c: list(feed["nimbus"])), now=T + 170, send=send, record=record)
            cs = _load("cases.json", {})
            check("a failed send is a case even when its text is not a warning (nimbus rows excluded)",
                  cs.get("tw-send-cumulus1", {}).get("job") == "telegram_send"
                  and "bill_watch" in cs["tw-send-cumulus1"]["title"] and "tw-send-nimbus" not in cs)
            feed["nimbus"] = []

            n = ingest_nimbus("\n".join(json.dumps(r) for r in [
                {"id": "a1", "t": T + 200, "kind": "task_run", "label": "skill-review",
                 "text": "skill-review: failed - Agent run failed"},
                {"id": "a2", "t": T + 201, "kind": "off", "label": "heartbeat-main", "text": "paused 3x"},
                {"id": "a3", "t": T + 202, "kind": "alive"}]), now=T + 203)
            n2 = ingest_nimbus(json.dumps({"id": "a1", "t": T + 200, "kind": "task_run"}), now=T + 204)
            check("nimbus ingest dedupes by id", n == 2 and n2 == 0)
            run_pass(readers, now=T + 100 + 52 * 3600, send=send, record=record)
            cs = _load("cases.json", {})
            check("nimbus failure becomes a case; paused heartbeat does not",
                  any(c["source"] == "nimbus" and c["job"] == "skill-review" for c in cs.values())
                  and not any(c["job"] == "heartbeat-main" for c in cs.values()))

            lines, att = brief_lines(now=T + 100 + 52 * 3600 + 60)
            text = "\n".join(lines)
            check("brief lists no corrections, only what is being handled",
                  "being handled automatically" in text and "Came back" not in text
                  and "stockscorecard" not in text
                  and not any("Telewarden:" in a for a in att))
            check("brief never quotes private text",
                  "Sell 10 shares" not in text and "holdings" not in text.lower())
            lines, att = brief_lines(now=T + 80 * 3600)
            check("a case open over 3 days says the fixer may be stuck",
                  any("may be stuck" in l for l in lines) and any("3 days" in a for a in att))
            saved = _load("cases.json", {})
            parked = json.loads(json.dumps(saved))
            for c in parked.values():
                if c["status"] in OPEN + ("fixing",):
                    c["status"] = "explained"
                    c["history"].append({"t": T + 79 * 3600, "status": "explained",
                                         "note": WAITING_NOTE + " (synthetic)"})
            _save("cases.json", parked)
            lines, att = brief_lines(now=T + 80 * 3600)
            check("S663: cases waiting for a session are listed, not called stuck or a decision",
                  any(l.startswith("• Waiting for a session (") for l in lines)
                  and not any("may be stuck" in l for l in lines)
                  and not any("3 days" in a or "need you" in a for a in att)
                  and "Sell 10 shares" not in "\n".join(lines))
            for c in parked.values():          # S707: a session's note, not the worker's
                if c["status"] == "explained":
                    c["history"][-1]["note"] = "S674: fix in; proof is Friday's run"
            _save("cases.json", parked)
            lines, att = brief_lines(now=T + 80 * 3600)
            check("S707: cases a session explained are listed as set aside, not called stuck",
                  any(l.startswith("• Explained by a session, set aside") for l in lines)
                  and not any("may be stuck" in l for l in lines)
                  and not any("3 days" in a for a in att))
            _save("cases.json", saved)
            offs = [json.loads(l) for l in (Path(td) / "events.jsonl").read_text().splitlines()
                    if '"off"' in l]
            check("paused heartbeats counted from the forwarder's batch",
                  len(offs) == 1 and offs[0].get("n") == 3)

            nb = next(c["id"] for c in _load("cases.json", {}).values()
                      if c["job"] == "skill-review")
            set_status(nb, "needs-buddy", "Is the C2 model meant to be off?", send=send,
                       now=T + 100 + 52 * 3600 + 90)
            set_status(nb, "needs-buddy", "asked again", send=send, now=T + 100 + 52 * 3600 + 95)
            check("needs-buddy (cannot be corrected) messages Buddy once",
                  len(sent) == 1 and "could not be corrected" in sent[0]
                  and "Is the C2 model" in sent[0])
            lines, att = brief_lines(now=T + 100 + 52 * 3600 + 120)
            check("brief shows what needs him",
                  any("Needs you (1)" in l for l in lines) and att)

            log_change("Telewarden built: one case per warning", now=T + 50)
            wk = T + 3 * 86400                     # past the first Sunday 18:00
            check("weekly recap sends once after Sunday 18:00",
                  maybe_weekly(wk, send=send) is True and maybe_weekly(wk + 60, send=send) is False)
            rec = sent[-1]
            check("weekly recap lists corrections, improvements and open decisions",
                  "Corrected (2)" in rec and "stockscorecard" in rec and "came back" in rec
                  and "weeklyjob" in rec
                  and "Improved (1)" in rec and "Telewarden built" in rec
                  and "Still needs you (1)" in rec)
            check("weekly recap never quotes private text",
                  "Sell 10 shares" not in rec and "holdings" not in rec.lower())
            # S664: the 11-16 recap (3819 chars) went out cut off; titles were cut mid-word.
            long_text = "Weekly recap\n" + "\n".join(f"- case {i}: " + "word " * 40 for i in range(40))
            got = []
            check("a long notice goes in numbered parts and loses nothing",
                  notify(long_text, send=lambda m: got.append(m) or True, now=T + 30 * 86400, limit=3800)
                  and len(got) > 1 and all(len(m) <= 3800 + 30 for m in got)
                  and got[0].startswith(f"🛡 Telewarden (1/{len(got)}): ")
                  and "\n".join(m.split(": ", 1)[1] for m in got) == long_text
                  and not any("truncated" in m for m in got))
            check("a notice part read back from another job's copy is still Telewarden's own",
                  classify({"job": "python3", "text": got[1], "source": "cirrus"})[0] == "own")
            check("a clipped title ends on a whole word, a short one is unchanged",
                  _clip('gateway: error="LLM request failed: connection refused"', 40)
                  == 'gateway: error="LLM request failed…'
                  and _clip("short title", 70) == "short title")
            cs = _load("cases.json", {})
            lc = next(c for c in cs.values() if c["status"] in OPEN and not c["private"])
            lc["sample"] = "gateway: " + "a long warning line " * 12 + "ends here (x1)"
            _save("cases.json", cs)
            before = len(sent)
            set_status(lc["id"], "needs-buddy", "synthetic", send=send, now=T + 30 * 86400 + 60)
            check("a needs-you notice shows the whole warning line",
                  len(sent) == before + 1 and "ends here (x1)" in sent[-1])
            wk2 = T + 17 * 86400
            check("a failed weekly send is retried, not lost",
                  maybe_weekly(wk2, send=lambda m: False) is False
                  and maybe_weekly(wk2 + 300, send=send) is True and "Quiet week" in sent[-1])
            global HEARTBEATS
            hb = Path(td) / "heartbeats.json"
            HEARTBEATS = str(hb)
            tnow = T + 100 + 52 * 3600 + 60
            hb.write_text(json.dumps({"macbook": {"status": "ok", "ts": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(tnow - 600))}}))
            st = _load("state.json", {})
            st["nimbus_alive"] = tnow - 3 * 3600
            _save("state.json", st)
            check("forwarder silent while the Mac is up is flagged",
                  any("forwarder silent" in a for a in brief_lines(now=tnow)[1]))
            hb.write_text(json.dumps({"macbook": {"status": "sleeping", "ts": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(tnow - 600))}}))
            check("a sleeping Mac's silent forwarder is not flagged",
                  not any("forwarder silent" in a for a in brief_lines(now=tnow)[1]))
            HEARTBEATS = None

            before = len(sent)
            for i in range(NOTIFY_PER_DAY + 2):
                notify(f"n{i}", send=send, now=T + 10 * 86400)
            check("notices capped per day", len(sent) - before == NOTIFY_PER_DAY)

            (Path(td) / "disabled").write_text("")
            check("kill switch stops the pass", run_pass(readers, now=T + 999999)[1] == "disabled")
            check("kill switch stops notices", notify("x", send=send) is False)
            check("kill switch shows in the brief", "switched off" in brief_lines()[0][0])

            cur = advance({}, [{"t": 5.0, "rid": "a"}, {"t": 5.0, "rid": "b"}])
            check("cursor keeps every id at the last second",
                  set(cur["ids"]) == {"a", "b"} and not new_rows([{"t": 5.0, "rid": "a"}], cur))
            check("epoch parses outbox and Skywarden times",
                  _epoch("2026-11-09T19:20:55-0500") and _epoch("2026-11-10 04:55:38"))

            # S685: Skywarden's held pass summaries, in full (fresh state).
            with tempfile.TemporaryDirectory() as td2:
                os.environ["TELEWARDEN_DIR"] = td2
                def sky(text, t, **k):
                    r = dict(row("skywarden", text, t, "skywarden"), held=True, ok=None, kind="summary")
                    r.update(k)
                    return r
                sfeed = {"skywarden": []}
                sread = {"skywarden": lambda c: list(sfeed["skywarden"])}
                sfeed["skywarden"] = [
                    sky("Daily check 11-26\n"
                        "alopecia-brief.service: failed since 11-20 07:00 (ProviderError); ticket T-1 queued; next check 11-27 10:00\n"
                        "foundation-renewal.service: failed (exit 1) daily, approvals lapsed; Cowork owns it; next check 11-27\n"
                        "OK: promises clean both boxes, nothing overdue; intake polling; no failed units on the allowlist", T),
                    sky("Daily check 11-26\nOK: promises clean, nothing overdue; credentials ok; no restarts attempted", T + 1),
                    sky("Skywarden needs direction [g1]:\nbillsnow stalled\nRaise the cap?", T + 2,
                        held=False, ok=True, kind="guidance")]
                run_pass(sread, now=T + 10, send=send)
                cs = _load("cases.json", {})
                ab = [c for c in cs.values() if c["source"] == "skywarden" and "alopecia" in c["title"]]
                check("S685: a held Skywarden finding becomes a case by unit; the known one joins it",
                      len(ab) == 1 and cs.get("case-f4", {}).get("count") == 1
                      and not [c for c in cs.values() if "OK:" in c["title"] or "direction" in c["title"]])
                check("S685: a held summary is not a lost send, and a guidance request is no case",
                      "tw-send-skywarden" not in cs and len(cs) == 2)
                sfeed["skywarden"].append(sky(
                    "Incident review: failed_runs:alopeciabrief\n"
                    "failed_runs:alopeciabrief: still failing, same ProviderError; ticket T-1 still queued", T + 86400))
                sfeed["skywarden"].append(sky(
                    "Checked per heartbeat. alopecia-brief.service: still failed since Nov20 07:00 (ProviderError). "
                    "No restarts attempted. Next check tomorrow.", T + 86401))
                run_pass(sread, now=T + 86410, send=send)
                cs = _load("cases.json", {})
                check("S685: the same unit in another phrasing, or in an old paragraph, adds to its count",
                      cs[ab[0]["id"]]["count"] == 3 and len(cs) == 2)
                bl, ba = brief_lines(now=T + 86420)
                check("S685: the brief lists Skywarden's latest pass, held",
                      any(l.startswith("• Skywarden's latest pass (") and "held, not sent" in l
                          and "still failed since Nov20" in l for l in bl))
                bl, ba = brief_lines(now=T + 86401 + (SILENT_H + 1) * 3600)
                check("S685: no Skywarden summary for 36h is flagged",
                      any("no Skywarden pass summary since" in l for l in bl)
                      and any("Skywarden" in a for a in ba))
                fx = ab[0]["id"]
                set_status(fx, "fixed", "patched", commit="abc1234", undo="git revert abc1234", now=T + 86500)
                sfeed["skywarden"].append(sky("Daily check\nalopecia-brief.service: still failed (old run)", T + 86500 + 3600))
                run_pass(sread, now=T + 86500 + 3610, send=send)
                inside = _load("cases.json", {})[fx]["status"]
                sfeed["skywarden"].append(sky("Daily check\nalopecia-brief.service: failed again", T + 86500 + 49 * 3600))
                run_pass(sread, now=T + 86500 + 49 * 3600 + 10, send=send)
                check("S685: a Skywarden repeat inside the fix's window is the old failure; after it, a regression",
                      inside == "fixed" and _load("cases.json", {})[fx]["status"] == "regressed")
                check("S685: Skywarden's full all-clear words are not warnings",
                      sky_items("Daily check\nOK: nothing overdue; no failed units") == []
                      and sky_items("Checked: nothing overdue (CUMULUS 10 offered). CIRRUS UNREADABLE (timeout).")
                      == ["CIRRUS UNREADABLE (timeout)."]
                      and sky_key("Promises: nothing overdue. CIRRUS UNREADABLE (timeout).") == "promises")
                # S707: the 12-02 13:13 and 12-03 10:00 passes, shortened. Each named one
                # finding; the rest was reasoning that made a case per sentence.
                s1 = sky_items(
                    "Daily check 12-02 (heartbeat-triggered review)\n"
                    "tailscalehealcumulus: unit is cirrus-tailscaleheal.service (every-5min self-heal). "
                    "Only the 13:10:23 run logged CONTROL_UNREACHABLE cumulus1 (c2 OK); exited 0/SUCCESS "
                    "same as all 10 prior runs this hour (all OK), so this is one blip in a long run of "
                    "clean checks and nothing that needs a restart or a ticket from me today at all. "
                    "Not a systemd failure, not allowlisted for restart. Single transient blip.\n"
                    "- hoaleads (cirrus-hoaleads): flagged overdue — ACTUALLY RUNNING (activating) at check time.")
                s2 = sky_items(
                    "Daily check 12-03\n"
                    "stalled:hoaleads: re-verified via tail_journal — service exited 0/SUCCESS at 03:02 EST. "
                    "Root cause confirmed: repeated HTTP 403 from the county site. "
                    "This is a completeness issue, not a process failure — not restarting per §3a.")
                check("S707: Skywarden's reasoning joins the finding it is about; 'ACTUALLY RUNNING' is clear",
                      len(s1) == 1 and sky_key(s1[0]) == "tailscalehealcumulus" and "Not a systemd" in s1[0]
                      and len(s2) == 1 and sky_key(s2[0]) == "hoaleads" and "not a process failure" in s2[0]
                      and sky_items("Daily check\nNot alerting — stale, already surfaced.")
                      == ["Not alerting — stale, already surfaced."])
                check("S685: the reader script passes the full text, held flag and kind",
                      '"held": held' in _SKY_SCRIPT and 'r.get("summary")' in _SKY_SCRIPT
                      and '"kind"' in _SKY_SCRIPT and "telewarden-lease" in _SKY_LEASE)
                # S785: the 12-18 10:01 pass, shortened. Both findings restate an issue
                # that already has a disposition and an owner; the stuck-request report
                # names an owner but not "nothing new", so it still counts.
                s3 = sky_items(
                    "Daily check 12-18\n"
                    "rime-health.service: still FAILED (exit 1, \"daily report still unconfirmed after "
                    "retries\"), active-failed since 09:35 EST today; not on restart/ticket allowlist "
                    "— confirmed REFUSED disposition already on file, owner Cowork implementation "
                    "review; no new action.\n"
                    "Underlying \"failed_runs:foundationrenewalcumulus\" ledger incident is pre-existing "
                    "(already under Cowork implementation review).")
                s4 = sky_items(
                    "Daily check 12-17\n"
                    "cirrus-intake: loop itself healthy (last completed poll 5.5m ago, not stale). But 2 "
                    "client requests are stuck: both blocked_on_evidence. Tried file_repair_ticket — "
                    "REFUSED: already assigned to Cowork implementation review. Reporting only.")
                s5 = sky_items("Daily check\nrime-health.service: FAILED again (exit 1), new error text.")
                check("S785: a restated, already-dispositioned finding is not a new occurrence",
                      s3 == [] and len(s4) == 1 and sky_key(s4[0]) == "intake"
                      and len(s5) == 1 and sky_key(s5[0]) == "rimehealth"
                      and sky_items("Daily check\nNot alerting — stale, already surfaced.")
                      == ["Not alerting — stale, already surfaced."])
            wd = lambda t: classify({"job": "cirrus_watchdog", "text": t, "source": "cirrus"})[0]
            check("S701: a watchdog repair is info (no case); a degraded report is a warning",
                  wd("🔧 *CIRRUS watchdog* (repaired):\n• com.cirrus.bot: kickstart OK") == "info"
                  and wd("⚠️ *CIRRUS watchdog* (degraded):\n• com.cirrus.x: monitor-only, not "
                         "auto-repaired — check the job log") == "warning")
            with tempfile.TemporaryDirectory() as qd:   # S701: quiet needs-buddy cases
                os.environ["TELEWARDEN_DIR"] = qd
                base_c = {"source": "cirrus", "private": False, "first": T, "last": T, "count": 1,
                          "days": {}, "status": "needs-buddy", "history": [], "explanation": "",
                          "fixed_at": None}
                qc = {"tw-q": dict(base_c, id="tw-q", job="x", title="x failed", sample="x failed", history=[]),
                      "tw-client-q": dict(base_c, id="tw-client-q", job="client_request",
                                          title="Client email unanswered", sample="", history=[])}
                retire_quiet(qc, T + QUIET_H * 3600 - 60)
                early = qc["tw-q"]["status"]
                retire_quiet(qc, T + QUIET_H * 3600 + 60)
                check("S701: a needs-buddy case quiet for 3 days closes; a client case does not",
                      early == "needs-buddy" and qc["tw-q"]["status"] == "accepted"
                      and qc["tw-q"]["history"][-1]["note"] == QUIET_NOTE
                      and qc["tw-client-q"]["status"] == "needs-buddy")
                _save("cases.json", qc)
                wt = weekly_text(T, T + QUIET_H * 3600 + 120)
                check("S701: the weekly recap lists it as gone quiet, not as by design",
                      "Went quiet, closed until it comes back (1)" in wt and "by design" not in wt)
                qn = []
                back = T + QUIET_H * 3600 + 3600
                touch_case(qc, "tw-q", {"t": back, "source": "cirrus", "job": "x"}, "x failed",
                           back + 5, {}, qn)
                check("S701: it reopens as needs-buddy when it comes back, with no new message",
                      qc["tw-q"]["status"] == "needs-buddy" and "quiet_at" not in qc["tw-q"] and qn == [])
                # S707: a case waiting for a session closes after 3 quiet days and, never
                # having been reported, comes back to the repair worker, not to Buddy.
                wnote = {"t": T, "status": "explained", "note": WAITING_NOTE + " (x)"}
                wc = {"tw-w": dict(base_c, id="tw-w", job="x", title="w", sample="w", status="explained",
                                   history=[wnote]),
                      "tw-s": dict(base_c, id="tw-s", job="x", title="s", sample="s", status="explained",
                                   history=[dict(wnote, note="S674: fix in; proof Friday")])}
                retire_quiet(wc, T + QUIET_H * 3600 + 60)
                check("S707: a waiting case quiet 3 days closes; a session-explained one stays",
                      wc["tw-w"]["status"] == "accepted" and wc["tw-w"].get("quiet_from") == "waiting"
                      and wc["tw-s"]["status"] == "explained")
                touch_case(wc, "tw-w", {"t": back, "source": "cirrus", "job": "x"}, "w", back + 5, {}, qn)
                check("S707: a quiet waiting case that comes back goes to the worker as new, no message",
                      wc["tw-w"]["status"] == "new" and "quiet_from" not in wc["tw-w"] and qn == [])
                _save("cases.json", {f"tw-{i}": dict(base_c, id=f"tw-{i}", job="x", title=f"q{i}",
                                                     sample="", status="accepted", last=T + i,
                                                     history=[{"t": T + 60, "status": "accepted",
                                                               "note": QUIET_NOTE}])
                                     for i in range(RECAP_MAX + 5)})
                wt = weekly_text(T, T + 120)
                fx = {f"tw-f{i}": dict(base_c, id=f"tw-f{i}", job="x", title=f"renewal {i}", sample="",
                                      status="fixed", history=[{"t": T + 60, "status": "fixed",
                                                                "note": "renewed on both hosts"}])
                      for i in range(4)}
                fx["tw-g"] = dict(fx["tw-f0"], id="tw-g", title="other",
                                  history=[{"t": T + 60, "status": "fixed", "note": "different fix"}])
                _save("cases.json", fx)
                ft = weekly_text(T, T + 120)
                check("S707: a bulk closure with one note is said once, with a count",
                      "Corrected (5):" in ft and ft.count("renewed on both hosts") == 1
                      and " and 3 similar: renewed on both hosts" in ft and "different fix" in ft)
                check("S707: the recap names the newest closed cases and counts the rest",
                      f"({RECAP_MAX + 5}):" in wt
                      and "- and 5 more" in wt and f"q{RECAP_MAX + 4}" in wt and "- q0\n" not in wt)
                vc = {}
                touch_case(vc, "case-vendor", {"t": T, "source": "cirrus", "job": "vendor_mail_watch"},
                           "x", T, {}, qn)
                vc["case-vendor"].update(status="fixed", fixed_at=T + 10, commit="none",
                                         title="Vendor-mail reminders: none open")
                touch_case(vc, "case-vendor", {"t": T + 3600, "source": "cirrus", "job": "vendor_mail_watch"},
                           "⚠️ Vendor/account mail needs attention", T + 3600, {}, qn)
                check("S707: a known case that comes back gets its own title and status, no message",
                      vc["case-vendor"]["title"] == "Vendor-mail reminder open"
                      and vc["case-vendor"]["status"] == "needs-buddy" and qn == [])
            os.environ["TELEWARDEN_DIR"] = td
            check("a fixed case asks for its job's row to be marked handled (stubbed here)", marked != [])
        finally:
            globals().update(live)
            if old is None:
                os.environ.pop("TELEWARDEN_DIR", None)
            else:
                os.environ["TELEWARDEN_DIR"] = old
    print("selftest", "OK" if ok else "FAILED")
    return 0 if ok else 1


def _arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def main():
    a = sys.argv[1:]
    if "--selftest" in a:
        return selftest()
    if "--brief" in a:
        print("\n".join(brief_lines()[0]))
        return 0
    if "--open" in a:
        rows = open_cases()
        if "--json" in a:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            for c in rows:
                print(f"{c['id']}  {c['status']:<10} x{c['count']:<3} {c['source']}/{c['job']}: {c['title'][:90]}")
        return 0
    if "--case" in a:
        print(json.dumps(_load("cases.json", {}).get(_arg("--case")), ensure_ascii=False, indent=1))
        return 0
    if "--set" in a:
        i = a.index("--set")
        c = set_status(a[i + 1], a[i + 2], a[i + 3], commit=_arg("--commit"),
                       undo=_arg("--undo"), verify_after=_arg("--verify-after"))
        print(f"{c['id']} -> {c['status']}")
        return 0
    if "--notify" in a:
        return 0 if notify(_arg("--notify")) else 1
    if "--log-change" in a:
        log_change(_arg("--log-change"))
        print("logged for the weekly recap")
        return 0
    if "--weekly" in a:                  # preview only; the pass sends it Sunday 18:00
        st = _load("state.json", {})
        now = time.time()
        unread = []
        traces = read_client_traces(WEEKLY_TRACE_DAYS, unread)
        print(weekly_text(st.get("weekly_sent") or now - 7 * 86400, now, traces, unread))
        return 0
    if "--ingest-nimbus" in a:
        print(f"ingested {ingest_nimbus(sys.stdin.read())}")
        return 0
    def record(ok, note):
        try:
            import job_status
            job_status.record("telewarden", ok=ok, note=note)
        except Exception:  # noqa: BLE001 -- the ledger is best-effort here
            pass
    ok, summary = run_pass(record=record)
    print(time.strftime("[%Y-%m-%d %H:%M:%S] ") + summary)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
