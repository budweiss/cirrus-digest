#!/usr/bin/env python3
"""
CIRRUS Flask API
Allows Cowork/Claude to trigger digest runs and make changes remotely.
Runs on port 5001, accessible via Cloudflare Tunnel at https://cirrus.cirrustask.com

Auth: ALL endpoints require the API token, including /status.
  X-API-Token: <credentials.json["api_token"]>
  or ?token=<api_token> query param

S67: the ?token= form is convenient but it puts a live admin credential in the
request line, which the WSGI server writes verbatim into logs/api-error.log --
cleartext, on disk, forever, and swept into every backup. That log is what leaked
tokens into a Cowork transcript in S67. `_RedactingRequestHandler` below strips
secret query params out of the logged request line; prefer the X-API-Token header
where you control the caller.
"""

from flask import Flask, jsonify, request, abort
import json
import re
import subprocess
import os
import shutil
import sys
import tempfile
from pathlib import Path
from datetime import datetime
from werkzeug.serving import WSGIRequestHandler

# S84 (T51): one definition, shared with cirrus_watchdog and dev_agent.
from launchd_util import launchctl_target, kickstart_cmd

app = Flask(__name__)
PROJECT_DIR = Path.home() / "projects/cirrus-digest"

# ── Auth ──────────────────────────────────────────────────────────────────────

with open(PROJECT_DIR / "config/credentials.json") as f:
    _creds = json.load(f)

SECRET_TOKEN = _creds.get("api_token", "")

# S64: separate, narrower token for the CUMULUS supervisor agent (Skywarden) --
# deliberately NOT the main SECRET_TOKEN, which unlocks every /admin/ route
# (deploys, approvals, service restarts). Skywarden only needs Time Machine
# status; giving it the full admin token would be far broader than its job
# requires, the same "narrow, explicit allowlist" principle already applied
# to its systemd/sudoers grant on cumulus1.
SUPERVISOR_TM_TOKEN = _creds.get("supervisor_tm_token", "")
SUPERVISOR_WATCH_TOKEN = _creds.get("supervisor_watch_token", "")

ALLOWED_SERVICES = {
    "com.cirrus.bot",
    "com.cirrus.daily",
    "com.cirrus.digest",
    "com.cirrus.api",
    "com.cirrus.offer",
}

def require_token():
    """Abort with 403 if the request doesn't include the correct API token.
    Accepts token via X-API-Token header OR ?token= query param (for web_fetch GET calls).
    """
    token = request.headers.get("X-API-Token", "") or request.args.get("token", "")
    if not SECRET_TOKEN or token != SECRET_TOKEN:
        abort(403, description="Invalid or missing API token.")


def require_supervisor_token():
    """Narrower auth for the one route Skywarden (CUMULUS supervisor) is allowed
    to call. Deliberately a SEPARATE check from require_token() — a leak of
    this token only ever exposes Time Machine status, not the full admin
    surface. Same header/query-param convention as require_token()."""
    token = request.headers.get("X-API-Token", "") or request.args.get("token", "")
    if not SUPERVISOR_TM_TOKEN or token != SUPERVISOR_TM_TOKEN:
        abort(403, description="Invalid or missing supervisor token.")

def require_watch_token():
    """Auth for the client-conversation digest (S78). A THIRD token, separate
    from both the main admin token and the Time Machine one, so each credential
    still maps to exactly one surface: a leak of this one exposes client
    conversation metadata and nothing else -- no deploys, no approvals, no
    backup control."""
    token = request.headers.get("X-API-Token", "") or request.args.get("token", "")
    if not SUPERVISOR_WATCH_TOKEN or token != SUPERVISOR_WATCH_TOKEN:
        abort(403, description="Invalid or missing supervisor watch token.")

@app.after_request
def no_cache(response):
    """Never cache API responses (Cloudflare) + allow browser calls (S40).

    CORS: the Buddy Daily Dashboard artifact fetches this API straight from
    its page (its tool bridge is unreliable when opened standalone). Allowing
    cross-origin GETs is safe here — every endpoint still requires the API
    token, so foreign pages without the token only ever see 403s.
    """
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response

# ── Health ─────────────────────────────────────────────────────────────────────

@app.route("/status")
def status():
    """Health check — includes stale proposal nudge (pending > 3 days)."""
    require_token()
    result = {"status": "ok", "cirrus": "running", "time": datetime.now().isoformat()}

    # Surface proposals that have been pending review for more than 3 days
    # so Cowork sessions notice them without having to call /admin/proposals.
    try:
        proposals_dir = PROJECT_DIR / "digests/proposals"
        stale = []
        if proposals_dir.exists():
            today = datetime.now().date()
            for f in sorted(proposals_dir.glob("proposal-*.md"), reverse=True):
                content = f.read_text()
                status_match = re.search(r"\*\*Status:\*\*\s*(.+)", content)
                if not status_match or status_match.group(1).strip() != "pending review":
                    continue
                date_match = re.match(r"proposal-(\d{4}-\d{2}-\d{2})", f.name)
                if not date_match:
                    continue
                proposal_date = datetime.strptime(date_match.group(1), "%Y-%m-%d").date()
                days = (today - proposal_date).days
                if days >= 3:
                    title_match = re.search(r"^#\s*Proposal:\s*(.+)", content, re.MULTILINE)
                    stale.append({
                        "name": f.name,
                        "days_pending": days,
                        "title": (title_match.group(1).strip()[:80] if title_match else f.stem)
                    })
        if stale:
            result["stale_proposals"] = stale
    except Exception as e:
        result["stale_proposals_error"] = str(e)

    # MacBook heartbeat freshness (Session 35 watchdog) — surfaced here so any
    # health check shows it without a separate call.
    try:
        hb = json.loads((PROJECT_DIR / "logs/heartbeats.json").read_text())
        mb = hb.get("macbook", {})
        if mb:
            age_min = int((datetime.now() -
                           datetime.fromisoformat(mb["ts"])).total_seconds() // 60)
            result["macbook_heartbeat"] = {"minutes_ago": age_min,
                                           "status": mb.get("status", "?"),
                                           "note": mb.get("note", "")[:120]}
    except Exception:
        pass

    from macbook_availability import status as availability_status
    result["macbook_availability"] = availability_status()
    return jsonify(result)

# ── Heartbeat (Session 35: MacBook runner watchdog) ───────────────────────────

@app.route("/admin/heartbeat")
def heartbeat():
    """Record a watchdog heartbeat from another machine (the MacBook).

    GET /admin/heartbeat?src=macbook&status=ok|repaired|degraded&note=...&os=...&token=...

    Written to logs/heartbeats.json (current state per src + last 20 history
    rows). cirrus_bot alerts Buddy when a src goes stale (>90 min) or checks
    in with a non-ok status (self-heal report).
    """
    require_token()
    src    = re.sub(r"[^a-z0-9_-]", "", request.args.get("src", "macbook").lower()) or "macbook"
    status = request.args.get("status", "ok")[:20]
    note   = request.args.get("note", "")[:400]
    osv    = request.args.get("os", "")[:40]

    hb_path = PROJECT_DIR / "logs/heartbeats.json"
    try:
        hb = json.loads(hb_path.read_text())
    except Exception:
        hb = {}
    now = datetime.now().isoformat(timespec="seconds")
    entry = hb.get(src, {})
    history = entry.get("history", [])
    history.append({"ts": now, "status": status, "note": note[:120]})
    hb[src] = {"ts": now, "status": status, "note": note, "os": osv,
               "history": history[-20:]}
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    hb_path.write_text(json.dumps(hb, indent=2) + "\n")
    return jsonify({"ok": True, "src": src, "recorded": now, "status": status})

# ── Tickets (Session 36: end-user direct intake P2) ──────────────────────────

@app.route("/admin/ticket")
def ticket_submit():
    """Create an end-user ticket (classify via dev_loop → ticket-queue.jsonl).

    GET /admin/ticket?requester=bill&project=snow&title=...&detail=...&token=...

    Designed for CUMULUS (P3) to call when routing intake requests; usable
    now by Cowork/Claude for testing. dev_agent does NOT read tickets yet —
    that wiring (with per-project patch scopes) is the next P2 step.
    Returns the ticket incl. tier + status (queued|session|refused)."""
    require_token()
    import dev_loop
    requester = re.sub(r"[^a-zA-Z0-9_-]", "", request.args.get("requester", ""))[:40]
    title = request.args.get("title", "").strip()[:200]
    detail = request.args.get("detail", "").strip()[:1000]
    projects = [p for p in re.split(r"[,\s]+", request.args.get("project", ""))
                if re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", p)]
    if not requester or not (title or detail):
        return jsonify({"error": "requester and title (or detail) required"}), 400
    ticket = dev_loop.ticket_create(requester, projects, title, detail,
                                    origin="api-ticket", project_dir=PROJECT_DIR)
    slim = {k: ticket[k] for k in ("id", "requester", "projects", "title",
                                    "tier", "tier_name", "tier_reason", "status")}
    return jsonify({"ok": True, "ticket": slim})

@app.route("/admin/tickets")
def ticket_list():
    """List tickets. GET /admin/tickets?status=queued|session|refused&token=..."""
    require_token()
    import dev_loop
    status = request.args.get("status", "")[:20]
    tickets = dev_loop.ticket_load(PROJECT_DIR, status=status)
    slim = [{k: t.get(k) for k in ("id", "created", "origin", "requester",
                                    "projects", "title", "tier", "tier_name",
                                    "status")} for t in tickets]
    return jsonify({"tickets": slim, "total": len(slim)})

# ── Approvals ──────────────────────────────────────────────────────────────────

@app.route("/admin/approvals/pending")
def approvals_pending():
    """Return all items in pending_approvals.json with status=pending."""
    require_token()
    pending_file = PROJECT_DIR / "config/pending_approvals.json"
    if not pending_file.exists():
        return jsonify({"pending": [], "total": 0})
    with open(pending_file) as f:
        all_items = json.load(f)
    pending = [i for i in all_items if i.get("status") == "pending"]
    return jsonify({"pending": pending, "total": len(pending)})

@app.route("/admin/approvals/all")
def approvals_all():
    """Return all items in pending_approvals.json regardless of status."""
    require_token()
    pending_file = PROJECT_DIR / "config/pending_approvals.json"
    if not pending_file.exists():
        return jsonify({"items": [], "total": 0})
    with open(pending_file) as f:
        all_items = json.load(f)
    return jsonify({"items": all_items, "total": len(all_items)})

@app.route("/admin/approvals/reject")
def approvals_reject():
    """Mark approval items as rejected.

    GET: /admin/approvals/reject?details=foo,bar&token=<token>
         Comma-separated detail strings to reject by exact match.
    GET: /admin/approvals/reject?all_pending=1&token=<token>
         Reject ALL items currently in pending status.
    """
    require_token()
    pending_file = PROJECT_DIR / "config/pending_approvals.json"
    if not pending_file.exists():
        return jsonify({"rejected": 0, "not_found": []})
    with open(pending_file) as f:
        all_items = json.load(f)

    if request.args.get("all_pending") == "1":
        rejected = []
        for item in all_items:
            if item.get("status") == "pending":
                item["status"] = "rejected"
                rejected.append(item["detail"])
        with open(pending_file, "w") as f:
            json.dump(all_items, f, indent=2)
        return jsonify({"rejected": len(rejected), "items": rejected, "not_found": []})

    # Reject by 1-based pending index (matches /approve numbering).
    # Needed because ?details= splits on commas, so any detail string
    # containing a comma can't be matched that way.
    idx_raw = request.args.get("idx", "")
    if idx_raw:
        try:
            idxs = {int(i) for i in idx_raw.split(",") if i.strip()}
        except ValueError:
            return jsonify({"error": "idx must be comma-separated integers"}), 400
        pending_items = [it for it in all_items if it.get("status") == "pending"]
        rejected = []
        for n, item in enumerate(pending_items, 1):
            if n in idxs:
                item["status"] = "rejected"
                rejected.append(f"{n}: {item.get('detail', '')[:80]}")
        with open(pending_file, "w") as f:
            json.dump(all_items, f, indent=2)
        bad = sorted(idxs - set(range(1, len(pending_items) + 1)))
        return jsonify({"rejected": len(rejected), "items": rejected,
                        "invalid_idx": bad})

    raw = request.args.get("details", "")
    targets = {d.strip() for d in raw.split(",") if d.strip()}
    if not targets:
        return jsonify({"error": "use ?details=... or ?all_pending=1"}), 400
    rejected = []
    for item in all_items:
        if item.get("detail", "") in targets and item.get("status") == "pending":
            item["status"] = "rejected"
            rejected.append(item["detail"])
    with open(pending_file, "w") as f:
        json.dump(all_items, f, indent=2)
    not_found = list(targets - set(rejected))
    return jsonify({"rejected": len(rejected), "items": rejected, "not_found": not_found})

@app.route("/admin/approvals/approve")
def approvals_approve():
    """Approve pending approval items AND execute their action.

    GET: /admin/approvals/approve?idx=2,4,5,6&token=<token>
         1-based indices into the CURRENT pending list (matches /approve
         numbering). Preferred — works even when a detail contains commas.
    GET: /admin/approvals/approve?details=foo,bar&token=<token>
         Exact detail-string match.

    Flips matched items to status="approved" immediately, then runs the
    action (PULL_MODEL pull / ADD_SOURCE feed add / CIRRUS_NOTE proposal
    draft) in a BACKGROUND thread — CIRRUS_NOTE proposals go through
    qwen2.5:72b and can take minutes, so the HTTP request returns right away.
    Poll /admin/approvals/all for final status and /read/log/approve-exec
    for per-item execution results.
    """
    require_token()
    pending_file = PROJECT_DIR / "config/pending_approvals.json"
    if not pending_file.exists():
        return jsonify({"approved": 0, "items": [], "invalid": []})
    with open(pending_file) as f:
        all_items = json.load(f)

    pending_items = [it for it in all_items if it.get("status") == "pending"]
    to_approve = []
    invalid = []

    idx_raw = request.args.get("idx", "")
    if idx_raw:
        try:
            idxs = {int(i) for i in idx_raw.split(",") if i.strip()}
        except ValueError:
            return jsonify({"error": "idx must be comma-separated integers"}), 400
        for n, item in enumerate(pending_items, 1):
            if n in idxs:
                to_approve.append(item)
        invalid = [str(i) for i in sorted(idxs - set(range(1, len(pending_items) + 1)))]
    else:
        raw = request.args.get("details", "")
        targets = {d.strip() for d in raw.split(",") if d.strip()}
        if not targets:
            return jsonify({"error": "use ?idx=... or ?details=..."}), 400
        matched = set()
        for item in pending_items:
            if item.get("detail", "") in targets:
                to_approve.append(item)
                matched.add(item.get("detail", ""))
        invalid = list(targets - matched)

    if not to_approve:
        return jsonify({"approved": 0, "items": [], "invalid": invalid}), 404

    for item in to_approve:
        item["status"] = "approved"
    with open(pending_file, "w") as f:
        json.dump(all_items, f, indent=2)

    _spawn_execute_approved(to_approve)

    return jsonify({
        "approved": len(to_approve),
        "items": [it.get("detail", "")[:80] for it in to_approve],
        "invalid": invalid,
        "executing": True,
        "note": "Actions running in background; poll /admin/approvals/all and /read/log/approve-exec",
    })

def _spawn_execute_approved(items):
    """Run cirrus_bot.execute_action() for each approved item in a daemon
    thread. Kept off the request path because CIRRUS_NOTE proposal drafting
    (qwen2.5:72b) is slow. Per-item results are logged to logs/approve-exec.log.
    Importing cirrus_bot is side-effect-free (its bot loop is guarded by
    __main__), so this only pulls in execute_action + helpers."""
    import threading

    def _worker(job_items):
        log_path = PROJECT_DIR / "logs" / "approve-exec.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)

        def _w(msg):
            with open(log_path, "a") as lf:
                lf.write(f"{datetime.now().isoformat()} {msg}\n")

        try:
            import sys
            if str(PROJECT_DIR) not in sys.path:
                sys.path.insert(0, str(PROJECT_DIR))
            import cirrus_bot
        except Exception as e:
            _w(f"FATAL: could not import cirrus_bot: {e}")
            return

        for it in job_items:
            detail = it.get("detail", "")[:80]
            try:
                _w(f"executing {it.get('type')}: {detail}")
                res = cirrus_bot.execute_action(it)
                _w(f"result: {res}")
            except Exception as e:
                _w(f"ERROR executing {detail}: {e}")

    threading.Thread(target=_worker, args=(items,), daemon=True).start()

# ── Run ────────────────────────────────────────────────────────────────────────

@app.route("/run/daily", methods=["GET", "POST"])
def run_daily():
    """Start a daily digest run. GET support added so Cowork's web_fetch
    (GET-only) can trigger runs. Output goes to logs/daily-manual.log so
    manual runs are inspectable via /read/log/daily-manual."""
    require_token()
    log_path = PROJECT_DIR / "logs" / "daily-manual.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logf = open(log_path, "a")
    logf.write(f"\n=== manual /run/daily @ {datetime.now().isoformat()} ===\n")
    logf.flush()
    proc = subprocess.Popen(
        ["python3", "-u", "cirrus_daily.py"],
        cwd=PROJECT_DIR,
        stdout=logf,
        stderr=subprocess.STDOUT
    )
    return jsonify({"status": "started", "pid": proc.pid, "job": "daily",
                    "log": "daily-manual"})

@app.route("/run/weekly", methods=["POST"])
def run_weekly():
    require_token()
    proc = subprocess.Popen(
        ["python3", "cirrus_digest.py"],
        cwd=PROJECT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE
    )
    return jsonify({"status": "started", "pid": proc.pid, "job": "weekly"})

@app.route("/run/extract", methods=["GET"])
def run_extract():
    """Re-run action extraction on a digest file.
    GET: /run/extract?name=daily-2026-07-05.md&token=<token>
    Output appends to logs/daily-manual.log (see /read/log/daily-manual)."""
    require_token()
    name = request.args.get("name", "").strip()
    if not re.fullmatch(r"(daily|digest)-[\w\-]+\.md", name):
        return jsonify({"error": "invalid digest name"}), 400
    path = PROJECT_DIR / "digests" / name
    if not path.exists():
        return jsonify({"error": "not found"}), 404
    log_path = PROJECT_DIR / "logs" / "daily-manual.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logf = open(log_path, "a")
    logf.write(f"\n=== manual /run/extract {name} @ {datetime.now().isoformat()} ===\n")
    logf.flush()
    proc = subprocess.Popen(
        ["python3", "-u", "extract_actions.py", str(path)],
        cwd=PROJECT_DIR, stdout=logf, stderr=subprocess.STDOUT
    )
    return jsonify({"status": "started", "pid": proc.pid, "digest": name})

# ── Read ───────────────────────────────────────────────────────────────────────

@app.route("/read/log/<logname>")
def read_log(logname):
    require_token()
    allowed = ["daily", "daily-error", "daily-manual", "bot", "bot-error", "digest", "tool_calls", "paywalls", "approve-exec", "learnwatch"]
    if logname not in allowed:
        return jsonify({"error": "log not found"}), 404
    if logname == "tool_calls":
        log_path = PROJECT_DIR / "tool_calls.log"
    elif logname == "paywalls":
        log_path = PROJECT_DIR / "logs" / "paywalls.log"
    else:
        log_path = PROJECT_DIR / "logs" / f"{logname}.log"
    if not log_path.exists():
        return jsonify({"error": "file not found"}), 404
    lines = log_path.read_text().splitlines()[-50:]
    return jsonify({"log": logname, "lines": lines})

@app.route("/dashboard")
def dashboard():
    """Serve the Buddy Daily Dashboard as a plain web page (S40).

    Deliberately NO token gate: this is static UI only — zero data, zero
    credentials in the file. Every data call it makes still requires the
    API token, which the user pastes once into the page's browser-local
    storage. Exists because the Claude app's artifact window is fully
    sandboxed (no tools, no network) when opened standalone.
    """
    page = PROJECT_DIR / "dashboard.html"
    if not page.exists():
        return jsonify({"error": "dashboard.html not deployed"}), 404
    return page.read_text(), 200, {"Content-Type": "text/html; charset=utf-8"}

@app.route("/estimate")
def estimate_demo():
    """Serve the Knight Property Services instant-estimate prototype (S48).

    Deliberately NO token gate: a public, prospect-facing marketing page — a
    static HTML file with zero data and zero credentials. Meant to be linked
    from Knight's Wix site as a 'Get an Instant Estimate' button. This is the
    shareable preview; a branded subdomain (estimate.cirrustask.com) or a
    Knight-owned domain can front it later.
    """
    page = PROJECT_DIR / "estimate.html"
    if not page.exists():
        return jsonify({"error": "estimate.html not deployed"}), 404
    return page.read_text(), 200, {"Content-Type": "text/html; charset=utf-8"}

@app.route("/read/inbox")
def read_inbox():
    """Unread-message headers from the enabled IMAP accounts (S40, 2026-07-17).

    Read-only: mailbox opened readonly + BODY.PEEK, so nothing gets marked
    as read. Headers only (from/subject/date) — bodies never leave CIRRUS.
    Feeds the dashboard's inbox panel. Outlook.com is NOT included (basic-
    auth IMAP retired by Microsoft; would need OAuth2 — future major item).
    """
    require_token()
    import imaplib as _imaplib
    import email as _email
    from email.header import decode_header as _dh
    from email.utils import parsedate_to_datetime as _pd

    def _dec(s):
        if not s:
            return ""
        out = []
        for part, enc in _dh(s):
            if isinstance(part, bytes):
                out.append(part.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(part)
        return "".join(out).strip()

    limit = min(int(request.args.get("limit", 10)), 25)
    try:
        from runtime_config import load_sources
        accounts = load_sources(PROJECT_DIR / "config/sources.json").get("email", {}).get("accounts", [])
    except Exception as e:
        return jsonify({"error": f"sources.json: {e}"}), 500

    result = []
    for account in accounts:
        if not account.get("enabled", True):
            continue
        label = account.get("label", account.get("address", "?"))
        password = _creds.get(account.get("credential_key", ""), "")
        entry = {"account": label, "address": account.get("address", ""),
                 "unread_total": 0, "messages": []}
        if not password:
            entry["error"] = "no credential"
            result.append(entry)
            continue
        try:
            m = _imaplib.IMAP4_SSL(account["imap_server"],
                                   account.get("imap_port", 993), timeout=20)
            m.login(account["address"], password)
            m.select("inbox", readonly=True)
            _, data = m.uid("search", None, "UNSEEN")
            uids = data[0].split() if data and data[0] else []
            entry["unread_total"] = len(uids)
            for uid in reversed(uids[-limit:]):
                try:
                    _, md = m.uid("fetch", uid,
                                  "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
                    msg = _email.message_from_bytes(md[0][1])
                    try:
                        dt = _pd(msg.get("Date", "")).strftime("%m-%d %H:%M")
                    except Exception:
                        dt = ""
                    entry["messages"].append({
                        "from": _dec(msg.get("From", ""))[:80],
                        "subject": _dec(msg.get("Subject", ""))[:120],
                        "date": dt,
                    })
                except Exception:
                    continue
            m.logout()
        except Exception as e:
            entry["error"] = str(e)[:120]
        result.append(entry)
    return jsonify({"accounts": result, "time": datetime.now().isoformat()})

@app.route("/read/file/<filename>")
def read_file(filename):
    require_token()
    allowed = ["cirrus_bot.py", "cirrus_daily.py", "cirrus_digest.py",
               "cirrus_rag.py", "extract_actions.py", "send_digest.py",
               "space_monitor.py", "cirrus_api.py"]
    if filename not in allowed:
        return jsonify({"error": "file not allowed"}), 403
    file_path = PROJECT_DIR / filename
    return jsonify({"filename": filename, "content": file_path.read_text()})

@app.route("/read/proposal/<name>")
def read_proposal(name):
    """Return the full content of a single proposal file.
    Name must match proposal-YYYY-MM-DD-N.md — no path traversal possible."""
    require_token()
    if not re.fullmatch(r"proposal-\d{4}-\d{2}-\d{2}-\d+\.md", name):
        return jsonify({"error": "invalid proposal name"}), 400
    path = PROJECT_DIR / "digests/proposals" / name
    if not path.exists():
        return jsonify({"error": "not found"}), 404
    return jsonify({"name": name, "content": path.read_text()})

@app.route("/read/digest/<name>")
def read_digest(name):
    """Return a digest, actions, or research output file by name.
    Allowed: daily-*.md, digest-*.md, daily-actions-*.md, weekly-actions-*.md,
    research-*.md. Actions live in digests/actions/, research in
    digests/research/ — resolved automatically. No path traversal possible."""
    require_token()
    if not re.fullmatch(r"[\w][\w\-\.]*\.md", name):
        return jsonify({"error": "invalid file name"}), 400
    digests_dir = PROJECT_DIR / "digests"
    # "latest" aliases — fixed URLs for clients that can't construct dated
    # names (e.g. Cowork scheduled runs, where web_fetch only allows literal
    # URLs). Resolves to the newest matching dated file; the response's
    # "name" field carries the real filename so callers can verify the date.
    latest_aliases = {
        "daily-latest.md":          (digests_dir,             "daily-????-??-??.md"),
        "digest-latest.md":         (digests_dir,             "digest-????-??-??.md"),
        "daily-actions-latest.md":  (digests_dir / "actions", "daily-actions-????-??-??.md"),
        "weekly-actions-latest.md": (digests_dir / "actions", "weekly-actions-????-??-??.md"),
    }
    if name in latest_aliases:
        alias_dir, pattern = latest_aliases[name]
        candidates = sorted(alias_dir.glob(pattern))  # ISO dates sort chronologically
        if not candidates:
            return jsonify({"error": "not found"}), 404
        path = candidates[-1]
        return jsonify({"name": path.name, "content": path.read_text()})
    if name.startswith(("daily-actions-", "weekly-actions-")):
        path = digests_dir / "actions" / name
    elif name.startswith("research-"):
        path = digests_dir / "research" / name
    elif name.startswith(("daily-", "digest-")):
        path = digests_dir / name
    else:
        return jsonify({"error": "file type not allowed"}), 403
    if not path.exists():
        return jsonify({"error": "not found"}), 404
    return jsonify({"name": name, "content": path.read_text()})

# ── Admin: Proposals ───────────────────────────────────────────────────────────

@app.route("/admin/proposals", methods=["GET"])
def list_proposals():
    """List all proposals with their current status."""
    require_token()
    proposals_dir = PROJECT_DIR / "digests/proposals"
    if not proposals_dir.exists():
        return jsonify({"proposals": []})
    results = []
    for f in sorted(proposals_dir.glob("proposal-*.md"), reverse=True):
        content = f.read_text()
        status_match = re.search(r"\*\*Status:\*\*\s*(.+)", content)
        title_match  = re.search(r"^#\s*Proposal:\s*(.+)", content, re.MULTILINE)
        results.append({
            "name":   f.name,
            "status": status_match.group(1).strip() if status_match else "unknown",
            "title":  title_match.group(1).strip()[:100] if title_match else f.stem,
        })
    return jsonify({"proposals": results})

@app.route("/admin/proposals/pending", methods=["GET"])
def pending_proposals():
    """List only pending proposals."""
    require_token()
    proposals_dir = PROJECT_DIR / "digests/proposals"
    if not proposals_dir.exists():
        return jsonify({"proposals": []})
    results = []
    for f in sorted(proposals_dir.glob("proposal-*.md"), reverse=True):
        content = f.read_text()
        status_match = re.search(r"\*\*Status:\*\*\s*(.+)", content)
        status = status_match.group(1).strip() if status_match else "unknown"
        if status == "pending review":
            title_match = re.search(r"^#\s*Proposal:\s*(.+)", content, re.MULTILINE)
            results.append({
                "name":   f.name,
                "status": status,
                "title":  title_match.group(1).strip()[:100] if title_match else f.stem,
            })
    return jsonify({"proposals": results})

@app.route("/admin/proposals/reject", methods=["GET", "POST"])
def reject_proposal():
    """Mark one or more proposals as rejected.
    GET:  /admin/proposals/reject?names=proposal-a.md,proposal-b.md&token=<token>
    POST: body {"names": [...]} with X-API-Token header
    """
    require_token()
    if request.method == "GET":
        names = [n.strip() for n in request.args.get("names", "").split(",") if n.strip()]
    else:
        data  = request.get_json() or {}
        names = data.get("names", [])
    if not names:
        return jsonify({"error": "missing names list"}), 400

    proposals_dir = PROJECT_DIR / "digests/proposals"
    results = []
    for name in names:
        if not re.match(r'^proposal-[\w\-]+\.md$', name):
            results.append({"name": name, "status": "skipped", "reason": "invalid filename"})
            continue
        path = proposals_dir / name
        if not path.exists():
            results.append({"name": name, "status": "not_found"})
            continue
        content = path.read_text()
        updated = re.sub(r'\*\*Status:\*\*\s*.+', '**Status:** rejected', content)
        updated = updated.replace(
            "- [ ] Rejected (not a good fit)",
            "- [x] Rejected (not a good fit)"
        )
        path.write_text(updated)
        results.append({"name": name, "status": "rejected"})
    return jsonify({"results": results})

@app.route("/admin/proposals/approve", methods=["GET", "POST"])
def approve_proposal():
    """Mark a proposal as approved.
    GET:  /admin/proposals/approve?name=proposal-a.md&token=<token>
    POST: body {"name": "..."} with X-API-Token header
    """
    require_token()
    if request.method == "GET":
        name = request.args.get("name", "").strip()
    else:
        data = request.get_json() or {}
        name = data.get("name", "")
    if not re.match(r'^proposal-[\w\-]+\.md$', name):
        return jsonify({"error": "invalid filename"}), 400
    path = PROJECT_DIR / "digests/proposals" / name
    if not path.exists():
        return jsonify({"error": "not found"}), 404
    content = path.read_text()
    updated = re.sub(r'\*\*Status:\*\*\s*.+', '**Status:** approved for implementation', content)
    path.write_text(updated)
    return jsonify({"name": name, "status": "approved"})

@app.route("/admin/proposals/implemented", methods=["GET", "POST"])
def implemented_proposal():
    """Mark one or more proposals as implemented and deployed.
    GET:  /admin/proposals/implemented?names=proposal-a.md,proposal-b.md&token=<token>
    POST: body {"names": [...]} with X-API-Token header
    """
    require_token()
    if request.method == "GET":
        names = [n.strip() for n in request.args.get("names", "").split(",") if n.strip()]
    else:
        data  = request.get_json() or {}
        names = data.get("names", [])
    if not names:
        return jsonify({"error": "missing names list"}), 400

    proposals_dir = PROJECT_DIR / "digests/proposals"
    results = []
    for name in names:
        if not re.match(r'^proposal-[\w\-]+\.md$', name):
            results.append({"name": name, "status": "skipped", "reason": "invalid filename"})
            continue
        path = proposals_dir / name
        if not path.exists():
            results.append({"name": name, "status": "not_found"})
            continue
        content = path.read_text()
        updated = re.sub(r'\*\*Status:\*\*\s*.+', '**Status:** implemented', content)
        updated = updated.replace(
            "- [ ] Implemented and deployed",
            "- [x] Implemented and deployed"
        )
        path.write_text(updated)
        results.append({"name": name, "status": "implemented"})
    return jsonify({"results": results})

# ── Admin: Email Omit ──────────────────────────────────────────────────────────

@app.route("/admin/omit", methods=["GET"])
def list_omit():
    """Return current email omit list."""
    require_token()
    omit_path = PROJECT_DIR / "config/email_omit.txt"
    if not omit_path.exists():
        return jsonify({"entries": []})
    entries = [l.strip() for l in omit_path.read_text().splitlines()
               if l.strip() and not l.strip().startswith("#")]
    return jsonify({"entries": entries})

@app.route("/admin/omit", methods=["GET", "POST"])
def add_omit():
    """Add a sender to the email omit list.
    GET:  /admin/omit?sender=email@example.com&token=<token>
    POST: body {"sender": "..."} with X-API-Token header
    """
    require_token()
    if request.method == "GET" and request.args.get("sender"):
        sender = request.args.get("sender", "").strip()
    else:
        data   = request.get_json() or {}
        sender = data.get("sender", "").strip()
    if not sender:
        return jsonify({"error": "missing sender"}), 400
    omit_path = PROJECT_DIR / "config/email_omit.txt"
    existing  = []
    if omit_path.exists():
        existing = [l.strip() for l in omit_path.read_text().splitlines()]
    active = [l.lower() for l in existing if l and not l.startswith("#")]
    if sender.lower() in active:
        return jsonify({"status": "already_exists", "sender": sender})
    with open(omit_path, "a") as f:
        if existing and existing[-1] != "":
            f.write("\n")
        f.write(f"{sender}\n")
    return jsonify({"status": "added", "sender": sender})

# ── Admin: Services ────────────────────────────────────────────────────────────

@app.route("/admin/service/restart", methods=["POST"])
def restart_service():
    """Restart a launchd service.
    Body: {"service": "com.cirrus.bot"}
    """
    require_token()
    data    = request.get_json() or {}
    service = data.get("service", "").strip()
    if service not in ALLOWED_SERVICES:
        return jsonify({"error": f"service not allowed: {service}"}), 400
    result = subprocess.run(
        kickstart_cmd(launchctl_target(service)),
        capture_output=True, text=True
    )
    if result.returncode == 0:
        return jsonify({"status": "restarted", "service": service})
    return jsonify({"status": "error", "service": service,
                    "stderr": result.stderr.strip()}), 500

@app.route("/admin/tm-status", methods=["GET"])
def tm_status():
    """S64 — READ-ONLY Time Machine health, for the CUMULUS supervisor (Skywarden)
    to monitor CIRRUS's OWC Envoy Pro FX backup without giving it the main
    admin token. Uses `defaults read` (goes through cfprefsd) rather than
    reading the plist file directly — direct file access to
    /Library/Preferences/com.apple.TimeMachine.plist is permission-denied
    even for buddy, confirmed live; `defaults read` works around that the
    same way this project's own backup-ordering check already did.
    tmutil latestbackup/status were considered and rejected: latestbackup
    needs Full Disk Access (a one-time GUI-only grant, not remotely
    grantable), and status only reports whether a backup is CURRENTLY
    running, not overall health.
    """
    require_supervisor_token()
    result = subprocess.run(
        ["defaults", "read", "/Library/Preferences/com.apple.TimeMachine"],
        capture_output=True, text=True, timeout=20)
    text = result.stdout or result.stderr

    m = re.search(r'AttemptDates\s*=\s*\((.*?)\);', text, re.DOTALL)
    attempt_dates = re.findall(r'"([^"]+)"', m.group(1)) if m else []
    m = re.search(r'RESULT\s*=\s*(-?\d+);', text)
    last_result = int(m.group(1)) if m else None

    return jsonify({
        "last_attempt": attempt_dates[-1] if attempt_dates else None,
        "last_result": last_result,
        "last_result_ok": last_result == 0 if last_result is not None else None,
        "attempt_count_seen": len(attempt_dates),
        "destination": "OWC Envoy Pro FX",
        "checked_at": datetime.now().isoformat(),
    })

@app.route("/admin/client-watch", methods=["GET"])
def client_watch_status():
    """S78 — READ-ONLY client-conversation digest, for Skywarden on CUMULUS.

    WHY THIS EXISTS. Skywarden runs on CUMULUS and reads CUMULUS files, so
    everything it learned about client conversations in S78 stopped at the box
    boundary. Meanwhile com.cirrus.intake is LIVE here and reads a DIFFERENT
    mailbox -- CIRRUS can answer a client entirely on its own. Every promise,
    duplicate answer and stalled thread on this box was therefore invisible to
    the only thing watching, and a supervisor that reports healthy while half
    the estate is unobserved is worse than one that admits it cannot see.

    Its OWN token, not the Time Machine one. require_supervisor_token() is
    documented on the promise that leaking it exposes backup status and nothing
    else; this route returns client names, subjects and promise text, so
    reusing that token would quietly turn that promise into a falsehood. A
    separate credential keeps "one token, one surface" true.

    Read-only: no writes, no sends, no state change of any kind.
    """
    require_watch_token()
    hours = request.args.get("hours", "168")
    try:
        hours = max(1, min(int(hours), 24 * 365))
    except ValueError:
        hours = 168

    out = {"box": "CIRRUS", "hours": hours, "checked_at": datetime.now().isoformat()}
    try:
        import client_promises
        import client_watch
    except Exception as e:
        # An import failure must NOT return an empty-but-valid digest -- the
        # caller would read it as "CIRRUS is clean". Same rule as the CUMULUS
        # probe: a check that could not run says so.
        return jsonify({**out, "error": f"import failed: {type(e).__name__}: {e}"}), 500

    def fold(name, fn):
        try:
            out[name] = fn()
        except Exception as e:
            out.setdefault("errors", {})[name] = f"{type(e).__name__}: {e}"

    fold("promises_overdue", lambda: [
        {"client": p.get("client"), "state": p.get("state"),
         "age_hours": p.get("age_hours"), "sla_hours": p.get("sla_hours"),
         "promise": str(p.get("promise"))[:160],
         "subject": str(p.get("subject"))[:100]}
        for p in client_promises.overdue()])
    fold("promises_open", lambda: len(client_promises.list_promises(state="open")))
    fold("promises_confirmed",
         lambda: len(client_promises.list_promises(state="confirmed")))
    fold("duplicate_answers", lambda: client_watch.duplicate_answers(hours=hours))
    fold("stalled_threads", lambda: client_watch.stalled_threads(hours=hours))
    fold("high_value_overwrites",
         lambda: client_watch.high_value_overwrites(hours=hours))
    # S78: "is intake WORKING", not "is it up". com.cirrus.intake is a KeepAlive
    # loop, so launchd reports a live PID whether the python inside it runs or
    # not -- which is exactly how it sat broken for an hour looking healthy.
    fold("intake_health", client_watch.intake_health)
    return jsonify(json.loads(json.dumps(out, default=str)))

@app.route("/admin/service/status", methods=["GET"])
def service_status():
    """List all com.cirrus.* launchd services and their run state."""
    require_token()
    # T33-OK: this process is launchd-spawned, so it inherits the SYSTEM
    # bootstrap namespace and `launchctl list` really does see the daemons.
    # That is why T33 tells callers to use this endpoint instead of asking
    # launchctl themselves over ssh, where the same call returns nothing.
    result = subprocess.run(["launchctl", "list"], capture_output=True, text=True)
    lines = [l for l in result.stdout.splitlines() if "cirrus" in l.lower()]
    return jsonify({"services": lines})





# ── Admin: Deploy ─────────────────────────────────────────────────────────────

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _requested_sha():
    """The optional ?sha= pin: None when absent, else the stripped value."""
    sha = request.args.get("sha", "").strip()
    return sha or None


def _pull(sha=None):
    """Update the CIRRUS checkout. Returns (ok, output, head).

    Without sha: `git pull --ff-only`, exactly as before; head is None.
    S750 (phase 2 fix 3): with sha, fetch, require that commit on origin/main,
    fast-forward to exactly it, and report HEAD. A commit pushed after the
    caller tested its own is then not deployed. ok is False unless HEAD ends
    up equal to sha, including when the box is already past it.
    """
    def git(*args):
        r = subprocess.run(["git", "-C", str(PROJECT_DIR), *args],
                           capture_output=True, text=True)
        return r.returncode, (r.stdout + r.stderr).strip()

    if sha is None:
        rc, out = git("pull", "--ff-only")
        return rc == 0, out, None
    if not _FULL_SHA_RE.match(sha):
        return False, "refused: sha must be a full 40-character lowercase commit id", None
    rc, out = git("fetch", "-q", "origin")
    if rc != 0:
        return False, f"git fetch failed: {out}", None
    rc, out = git("merge-base", "--is-ancestor", sha, "origin/main")
    if rc != 0:
        return False, f"refused: {sha} is not on origin/main {out}".strip(), None
    rc, out = git("merge", "--ff-only", sha)
    rc_head, head = git("rev-parse", "HEAD")
    head = head if rc_head == 0 else None
    if rc != 0:
        return False, out, head
    if head != sha:
        return False, (f"{out}\nHEAD is {head}, not the pinned {sha} "
                       "(already past it?); not deployed as pinned"), head
    return True, out, head


def _pull_reply(ok, output, head, sha):
    """The reply's pull result; head and pinned appear only for a pinned pull."""
    reply = {"ok": ok, "output": output}
    if sha is not None:
        reply.update(head=head, pinned=sha)
    return reply


@app.route("/admin/deploy", methods=["GET"])
def deploy():
    """Pull latest from GitHub and optionally restart a service.

    Cowork pushes a file to GitHub, then calls this endpoint so CIRRUS
    pulls it down and restarts the relevant service — no SSH or SCP needed.

    GET: /admin/deploy?job=com.cirrus.bot&token=<token>
         ?job=none   to skip restart
         &sha=<40-hex>  optional (S750): deploy exactly that commit and report
                        it as git.head; see _pull
    """
    require_token()
    job = request.args.get("job", "none").strip()
    sha = _requested_sha()

    # Pull from GitHub (to exactly `sha` when one is given)
    git_ok, git_output, head = _pull(sha)
    if git_ok:
        try:
            from runtime_config import check_all
            check_all(PROJECT_DIR / "config")
        except Exception:
            git_ok = False
            git_output += "\nruntime configuration preflight FAILED"

    # Optionally restart a service
    restart_info = None
    if git_ok and job and job != "none":
        if job not in ALLOWED_SERVICES:
            return jsonify({
                "git": _pull_reply(git_ok, git_output, head, sha),
                "restart": {"error": f"service not allowed: {job}"}
            }), 400
        r = subprocess.run(
            kickstart_cmd(launchctl_target(job)),
            capture_output=True, text=True
        )
        restart_info = {
            "service": job,
            "status": "restarted" if r.returncode == 0 else "error",
            "stderr": r.stderr.strip()
        }

    return jsonify({
        "git": _pull_reply(git_ok, git_output, head, sha),
        "restart": restart_info
    })


def _cumulus_pull(sha=None):
    """CUMULUS's half of deploy-all. Returns (ok, output).

    Without sha: `git pull --ff-only`, as before. With sha (already checked by
    _pull to be 40 hex, so safe in the remote command): fetch, require it on
    origin/main, fast-forward to exactly it, and require HEAD=<sha>.
    """
    if sha is not None and not _FULL_SHA_RE.match(sha):
        return False, "refused: sha must be a full 40-character lowercase commit id"
    if sha is None:
        update = "git pull --ff-only 2>&1 && "
        report = "echo HEAD=$(git rev-parse --short HEAD)"
    else:
        update = (f"git fetch -q origin 2>&1 && "
                  f"git merge-base --is-ancestor {sha} origin/main && "
                  f"git merge --ff-only {sha} 2>&1 && ")
        report = "echo HEAD=$(git rev-parse HEAD)"
    try:
        cum = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=20", "-o", "BatchMode=yes",
             "buddy@192.168.0.204",
             "cd /home/buddy/cirrus-digest && " + update +
             "python3 runtime_config.py --account cumulus-research && " + report],
            capture_output=True, text=True, timeout=60
        )
        out = (cum.stdout + cum.stderr).strip()
        ok = cum.returncode == 0
    except subprocess.TimeoutExpired:
        return False, "timeout reaching cumulus1 (VPN/LAN down?)"
    if ok and sha is not None and f"HEAD={sha}" not in out.split():
        ok = False
        out += f"\nCUMULUS HEAD is not the pinned {sha}; not deployed as pinned"
    return ok, out


@app.route("/admin/deploy-all", methods=["GET"])
def deploy_all():
    """Pull latest on CIRRUS, then trigger CUMULUS to pull too — one call, both boxes.

    GET: /admin/deploy-all?job=none&token=<token>
         ?job=com.cirrus.api   optional: restart a CIRRUS service (same allowlist as /deploy)
         &sha=<40-hex>  optional (S750): both boxes go to exactly that commit
                        and report it (CIRRUS as cirrus.head, CUMULUS as
                        HEAD=<sha> in its output); see _pull
    The CUMULUS pull is ff-only and NON-destructive: on any conflict it reports the
    failure without force-resetting local data. Host paths/mailboxes live in
    ignored runtime overlays, and both source configurations are validated.
    """
    require_token()
    job = request.args.get("job", "none").strip()
    sha = _requested_sha()

    # 1. CIRRUS pull (to exactly `sha` when one is given)
    cirrus_ok, cirrus_out, head = _pull(sha)
    if cirrus_ok:
        try:
            from runtime_config import check_all
            check_all(PROJECT_DIR / "config")
        except Exception:
            cirrus_ok = False
            cirrus_out += "\nruntime configuration preflight FAILED"

    # 2. Optional CIRRUS service restart
    restart_info = None
    if cirrus_ok and job and job != "none":
        if job not in ALLOWED_SERVICES:
            return jsonify({
                "cirrus": _pull_reply(cirrus_ok, cirrus_out, head, sha),
                "restart": {"error": f"service not allowed: {job}"},
                "cumulus": {"ok": None, "output": "skipped (bad job)"},
            }), 400
        r = subprocess.run(
            kickstart_cmd(launchctl_target(job)),
            capture_output=True, text=True
        )
        restart_info = {
            "service": job,
            "status": "restarted" if r.returncode == 0 else "error",
            "stderr": r.stderr.strip(),
        }

    # 3. CUMULUS pull over the existing CIRRUS->cumulus1 SSH link (ff-only, non-destructive)
    if sha is not None and not cirrus_ok:
        cumulus_ok, cumulus_out = None, "skipped: the pinned CIRRUS pull failed"
    else:
        cumulus_ok, cumulus_out = _cumulus_pull(sha)

    return jsonify({
        "cirrus": _pull_reply(cirrus_ok, cirrus_out, head, sha),
        "restart": restart_info,
        "cumulus": {"ok": cumulus_ok, "output": cumulus_out},
    })

# ── Write (token-protected) ────────────────────────────────────────────────────

# ── Admin: Upload Config ───────────────────────────────────────────────────────

# Config files that can be uploaded via the API.
# credentials.json is intentionally excluded — overwriting it would revoke API access.
ALLOWED_CONFIG_UPLOADS = {
    "cookies.json",
    "cookie_watchlist.json",
    "sources.json",
    "email_omit.txt",
    "pending_approvals.json",
}

@app.route("/admin/upload-config", methods=["POST"])
def upload_config():
    """Upload (create or overwrite) a file in the config directory.

    Body: {"filename": "cookies.json", "content": "..."}

    - filename must be in the allowlist (credentials.json is excluded)
    - Content is written to PROJECT_DIR/config/<filename>
    - cookies.json is chmod 600 automatically
    """
    require_token()
    data = request.get_json()
    if not data or "filename" not in data or "content" not in data:
        return jsonify({"error": "missing filename or content"}), 400

    filename = data["filename"].strip()

    # Reject path traversal, hidden files, or anything not on the allowlist
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return jsonify({"error": "invalid filename"}), 400
    if filename not in ALLOWED_CONFIG_UPLOADS:
        return jsonify({"error": f"filename not allowed: {filename}"}), 403

    config_path = PROJECT_DIR / "config" / filename
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(data["content"])

    # Restrict permissions on sensitive files
    if filename in ("cookies.json",):
        os.chmod(config_path, 0o600)

    return jsonify({
        "status": "written",
        "filename": filename,
        "bytes": len(data["content"])
    })

WRITE_FILE_ALLOWED = ["cirrus_bot.py", "cirrus_daily.py", "cirrus_digest.py",
                      "cirrus_rag.py", "extract_actions.py", "send_digest.py",
                      "space_monitor.py", "config/sources.json"]


def _write_file_log(filename, nbytes, outcome):
    """One line per /write/file call in the API's existing log: name and byte
    count only, never content. A month of no lines is the evidence for
    retiring the endpoint (S750)."""
    line = f"{datetime.now().isoformat()} write-file {filename} {nbytes} bytes {outcome}\n"
    try:
        log_path = PROJECT_DIR / "logs" / "api-error.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a") as lf:
            lf.write(line)
    except OSError as e:
        print(f"write-file log failed ({type(e).__name__}): {line}",
              file=sys.stderr, flush=True)


@app.route("/write/file/<filename>", methods=["POST"])
def write_file(filename):
    """Overwrite one allowlisted program in place.

    S750 (phase 2 fix 2): this wrote live, git-tracked programs with no syntax
    check, no safe replace and no way back. It is kept because its callers are
    unknown, but now: Python that does not compile is refused and the old file
    is left as it was; the new content goes to a temporary file that
    os.replace() swaps in, so a reader never sees half a file; the previous
    version is kept beside it as <name>.bak (git-ignored) for rollback; and
    every call writes one line to logs/api-error.log.
    """
    require_token()
    if filename not in WRITE_FILE_ALLOWED:
        _write_file_log("(name not on the list)", 0, "refused")
        return jsonify({"error": "file not allowed"}), 403
    file_path = PROJECT_DIR / filename
    data = request.get_json()
    if not data or "content" not in data or not isinstance(data["content"], str):
        _write_file_log(filename, 0, "refused: missing content")
        return jsonify({"error": "missing content"}), 400
    content = data["content"]
    nbytes = len(content.encode("utf-8", "surrogatepass"))
    if filename.endswith(".py"):
        try:
            compile(content, filename, "exec")
        except (SyntaxError, ValueError) as e:
            _write_file_log(filename, nbytes, "refused: does not compile")
            return jsonify({
                "error": f"refused: {filename} does not compile "
                         f"({type(e).__name__}, line {getattr(e, 'lineno', None)}); "
                         "the old file is unchanged",
                "filename": filename,
            }), 400
    backup = file_path.with_name(file_path.name + ".bak")
    fd, tmp_name = tempfile.mkstemp(dir=str(file_path.parent),
                                    prefix=file_path.name + ".", suffix=".bak")
    try:
        with os.fdopen(fd, "w") as tf:
            tf.write(content)
        if file_path.exists():
            shutil.copy2(str(file_path), str(backup))
            shutil.copymode(str(file_path), tmp_name)
        else:
            os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, str(file_path))
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    _write_file_log(filename, nbytes, "written")
    return jsonify({"status": "written", "filename": filename, "bytes": nbytes,
                    "rollback": backup.name if backup.exists() else None})

# ── Access-log redaction (S67) ────────────────────────────────────────────────
# require_token() accepts ?token=<api_token>, so the admin token rides in the
# request line. WSGIRequestHandler.log_request writes that line verbatim, which
# means every admin call has been persisting a live credential in cleartext to
# logs/api-error.log. In S67 a routine read-only log grep on the Cowork side
# matched those lines and pulled tokens into the session transcript.
#
# Scrubbing at the point of logging is the fix that actually removes the secret
# from disk. The Cowork-side scrubber (runner/redact.py) stays as the second
# layer: it covers logs written before this deploy, and any other server or tool
# whose logs we read.
_SECRET_QS_PARAMS = ("token", "api_token", "key", "api_key", "password", "secret")
_QS_REDACT_RE = re.compile(
    r"(?i)\b(" + "|".join(_SECRET_QS_PARAMS) + r")=([^&\s]+)")


def _redact_request_line(line):
    """Replace secret query-param values in a request line with [REDACTED].

    Keeps method, path, other params and the HTTP version, so the access log
    stays just as useful for debugging -- only the credential is removed.
    """
    return _QS_REDACT_RE.sub(r"\1=[REDACTED]", line)


class _RedactingRequestHandler(WSGIRequestHandler):
    """WSGI handler that never writes a credential into the access log.

    Overriding `requestline` alone is NOT enough and was the first attempt here:
    current werkzeug builds its log message from `self.command`/`self.path`/
    `self.request_version` and only falls back to `self.requestline` if those
    are missing, so redacting requestline was a silent no-op. Caught by the
    server-side raw-token count in `scrub-verify` rather than by reading the
    code -- which is exactly why that count exists and is measured ON CIRRUS
    where the Cowork scrubber cannot mask it. Both attributes are redacted now.
    """

    def log_request(self, code="-", size="-"):
        original_line, original_path = self.requestline, self.path
        try:
            self.requestline = _redact_request_line(original_line)
            self.path = _redact_request_line(original_path)
            super().log_request(code, size)
        finally:
            # These attributes are read elsewhere in the handler, so redaction
            # stays strictly a logging concern and cannot change behaviour.
            self.requestline, self.path = original_line, original_path


def _selftest_kickstart():
    """Offline check: `python3 cirrus_api.py --selftest-kickstart`.

    S84. The bug this guards was invisible for a day: launchctl_target() named
    the right domain, the deploy reported a failure, and the service went on
    running the old code. Nothing here touches launchd -- it only checks the
    argv we would hand it.
    """
    cases = [
        # (target, must the command be sudo-ed?, why)
        ("system/com.cirrus.bot", True,
         "a LaunchDaemon needs root -- this is the case that was broken"),
        ("system/com.cirrus.api", True, "same, for the API itself"),
        ("gui/501/com.ollama.serve", False,
         "a user agent must NOT be sudo-ed: root has no gui/<uid> session"),
        ("gui/0/com.cirrus.daily", False, "any gui/ target stays unprivileged"),
    ]
    bad = 0
    for target, want_sudo, why in cases:
        cmd = kickstart_cmd(target)
        got_sudo = cmd[0] == "sudo"
        ok = got_sudo == want_sudo and cmd[-1] == target and "kickstart" in cmd
        print(("  ok   " if ok else "  FAIL ") + " ".join(cmd) + "   # " + why)
        bad += 0 if ok else 1

    # -n matters: without it a missing NOPASSWD grant BLOCKS on a password
    # prompt that no deploy can answer, turning a clear error into a hang.
    sys_cmd = kickstart_cmd("system/com.cirrus.bot")
    ok = "-n" in sys_cmd
    print(("  ok   " if ok else "  FAIL ") + "sudo is non-interactive (-n)")
    bad += 0 if ok else 1

    # argv must stay a LIST -- a string would go through a shell.
    ok = isinstance(sys_cmd, list) and all(isinstance(a, str) for a in sys_cmd)
    print(("  ok   " if ok else "  FAIL ") + "argv is a list, so no shell is involved")
    bad += 0 if ok else 1

    print("kickstart selftest:", "PASSED" if not bad else f"{bad} FAILED")
    return bad


def _selftest_redaction():
    """Offline check: `python3 cirrus_api.py --selftest-redaction`."""
    cases = [
        ('GET /admin/approvals/all?token=677e0ef2c910c560597371f6b7e6cc8f&cb=1784291184 HTTP/1.1',
         'token=[REDACTED]', '677e0ef2'),
        ('GET /status?token=abc123def456 HTTP/1.1', 'token=[REDACTED]', 'abc123def456'),
        ('GET /admin/heartbeat?src=macbook&status=ok&token=deadbeefdeadbeef HTTP/1.1',
         'src=macbook', 'deadbeefdeadbeef'),
        # The bare `self.path` form werkzeug actually logs — no method, no HTTP
        # version. Missing this is what made the first version a silent no-op.
        ('/admin/approvals/all?token=677e0ef2c910c560597371f6b7e6cc8f&cb=1784291184',
         'cb=1784291184', '677e0ef2'),
        ('/status?token=abc123def456', 'token=[REDACTED]', 'abc123def456'),
    ]
    bad = 0
    for line, must_have, must_not in cases:
        out = _redact_request_line(line)
        ok = must_have in out and must_not not in out
        print(("  ok   " if ok else "  FAIL ") + out)
        bad += 0 if ok else 1
    print("redaction selftest:", "PASSED" if not bad else f"{bad} FAILED")
    return bad


if __name__ == "__main__":
    import sys
    if "--selftest-redaction" in sys.argv:
        raise SystemExit(1 if _selftest_redaction() else 0)
    if "--selftest-kickstart" in sys.argv:
        raise SystemExit(1 if _selftest_kickstart() else 0)
    # Bind to localhost only — Cloudflare tunnel connects via 127.0.0.1,
    # so external access still works via the tunnel. Binding to 0.0.0.0
    # would expose port 5001 to anyone on the local network unnecessarily.
    app.run(host="127.0.0.1", port=5001,
            request_handler=_RedactingRequestHandler)
