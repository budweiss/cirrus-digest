"""Tool registry for the CUMULUS supervisor agent (B1) — v1 skeleton.

Every function here is a tool the claude-agent-sdk reasoning pass can call.
Design rules (CUMULUS.md sec 8a, sec 4):
  - No generic get_secret()-style tool is exposed to the agent's own
    reasoning context. Secrets are read here, in plain Python, and used
    server-side (an HTTP call, a subprocess arg) — never returned as a
    tool result the LLM would see.
  - Reversible actions (restart_service/reset_failed) are allow-listed
    TWICE: once in /etc/sudoers.d/cumulus-supervisor (the real gate) and
    again here in Python (defense in depth — a bug in this file alone
    can't reach an unlisted unit, since sudo would still refuse it).
  - Every call — success or failure — is ledgered.
"""
import hashlib
import json
import time
import opus_approval
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from ledger import TIER_AUTO, TIER_NAME, ledger_append

SECRETS_PATH = Path("/opt/cumulus-supervisor/state/secrets.json")
# The app checkout Skywarden READS from (never writes to). Only used by
# check_open_client_promises, which imports the promise ledger module.
APP_DIR = Path("/home/buddy/cirrus-digest")

# Must match /etc/sudoers.d/cumulus-supervisor's Cmnd_Alias lists exactly --
# and that is now ASSERTED, not just asked for: selftest() parses the sudoers
# file and diffs it against this set. The two drifting apart is silent from
# here (restart_service would pass its own allowlist check and then be refused
# by sudo), and "must match" written in a comment is the same kind of
# hand-maintained promise that T44 was about.
#
# THIS IS THE RESTART ALLOWLIST -- authority to ACT. It is deliberately NOT the
# same list as what heartbeat.py can SEE; heartbeat asks systemd for every
# failed unit on the box (S81/T44). Seeing more must never mean doing more.
ALLOWED_UNITS = {
    "cirrus-api.service",
    "cirrus-bot.service",
    "cirrus-billnewdev.service",
    "cirrus-billsnow.service",
    "cirrus-hoaleads.service",
    "cirrus-modelhealth.service",
    "cirrus-pedagogy.service",
    "cumulus-creds-materialize.service",
    "cumulus-intake.service",
    # S81, Buddy 2026-08-27: "yes, let Skywarden restart offer and cloudflared."
    # Extended to the whole ALWAYS-ON class, which is one coherent judgment:
    # a long-running service that has died is doing nothing useful, so
    # restarting it can only improve matters and is trivially reversible.
    "cirrus-offer.service",        # Aggie's PDF generator, www.cirrustask.com
    "cloudflared.service",         # the tunnel that publishes it -- if this is
                                   # down the site is simply gone
    "halftime-serve.service",      # Justin's dashboard
    "ollama.service",              # local LLM; halftime-catalogue depends on it
    #
    # DELIBERATELY NOT ADDED -- the oneshot batch jobs (opportunity-scout,
    # halftime-catalogue, halftime-routing, cumulus-daily-brief,
    # entity-kb-weekly-digest). Restarting a oneshot RE-RUNS THE WHOLE JOB,
    # which is a different act from reviving a dead server:
    #   * the ones that email a client would re-send it, and an agent
    #     auto-re-sending client mail is precisely what the standing
    #     external-send rule forbids;
    #   * the scout costs real API spend per run.
    # They are watched (heartbeat sees every failed unit) and reported. That is
    # the intended split: detection is automatic, re-running a batch job is not.
}


def ticket_units():
    """Repair-ticket authority is separate from restart authority."""
    path = Path("/etc/cumulus-supervisor-ticket-units.json")
    if not path.exists():
        path = Path(__file__).resolve().parent / "ticket_units.json"
    try:
        values = json.loads(path.read_text())
        return set(values) if isinstance(values, list) else set()
    except (OSError, ValueError, TypeError):
        return set()


def _normalize_unit(unit: str) -> str:
    unit = (unit or "").strip()
    if unit and not unit.endswith(".service"):
        unit += ".service"
    return unit


def _load_secrets() -> dict:
    with open(SECRETS_PATH) as f:
        return json.load(f)


def _run(cmd: list, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


# ── Read-only checks ─────────────────────────────────────────────────────────

FLEET_ALIASES = {"fleetcontroller.service", "cirrus-fleetcontroller.service", "fleet-controller.service"}


# S825: ledger jobs whose unit has another name. Skywarden looked these up by job name, got "could not
# be found" and reported that it could not gather evidence (17 times). Read-only checks only.
JOB_UNITS = {"foundationrenewalcumulus.service": "foundation-renewal.service",
             "rimehealth.service": "rime-health.service"}


def _fleet_status():
    import completeness
    feed = completeness.supervisor_feed(force=True)
    jobs = feed.get('jobs') if isinstance(feed, dict) else None
    row = jobs.get('fleetcontroller') if isinstance(jobs, dict) else None
    valid = isinstance(row, dict) and type(row.get('epoch')) in (int, float)
    fresh = valid and 0 <= time.time()-row['epoch'] <= 180
    return json.dumps({'host': 'cumulus1', 'scope': 'user', 'owner': 'buddy',
                       'unit': 'fleet-controller.service', 'status': row,
                       'ok': bool(fresh and row.get('ok') is True),
                       'evidence': 'fresh controller observation' if fresh else 'missing, malformed or stale controller observation',
                       'authority': 'read-only; no restart or repair-ticket authority'})


def check_service_status(unit: str) -> str:
    """Report a systemd unit's current load/active/sub state. Read-only, no sudo."""
    unit = _normalize_unit(unit)
    unit = JOB_UNITS.get(unit, unit)
    if unit in FLEET_ALIASES:
        out = _fleet_status()
    else:
        r = _run(["systemctl", "status", unit, "--no-pager", "-l"])
        out = (r.stdout or r.stderr).strip()
    ledger_append({"event": "check", "tool": "check_service_status",
                   "tier_name": "read-only", "detail": unit,
                   "result": out[:200]})
    return out


def check_open_client_promises() -> str:
    """What have we told a client we would do, and not done? Read-only.

    S78. Skywarden watches services, and every service was healthy on the day
    CUMULUS offered Bill a 224-row workbook, took his "yes", and never built it.
    The machine was fine; the CONVERSATION broke, and nothing was looking at
    conversations. This is that check.

    It reports, it does not fix. Delivering a client deliverable -- and any
    client send at all -- is firmly in the NEVER tier of the operating contract
    and stays there. The right action on a hit is alert_buddy (a client is
    waiting), or request_guidance if it is unclear what is blocking.
    """
    # S78 — two things were wrong here and both are fixed. It used to `import
    # client_promises` off APP_DIR, which could never work (this account cannot
    # traverse /home/buddy), so it shipped reporting UNREADABLE on every run.
    # And it only ever looked at CUMULUS, while CIRRUS answers a different
    # mailbox of its own. Both boxes now, through their scoped read paths.
    late, notes = _both_boxes(48, "promises_overdue")
    counts = []
    for box, fn in (("CUMULUS", _client_digest), ("CIRRUS", _cirrus_digest)):
        try:
            d = fn()
            counts.append(f"{box}: {d.get('promises_open', 0)} offered, "
                          f"{d.get('promises_confirmed', 0)} confirmed")
        except Exception:
            pass          # already reported by _both_boxes as a note

    if not late:
        out = "OK — nothing overdue. " + "; ".join(counts)
    else:
        lines = [f"{len(late)} client promise(s) OVERDUE:"]
        for pr in late:
            lines.append(
                f"  • [{pr.get('_box')}] {pr.get('client')} — "
                f"\"{str(pr.get('promise'))[:110]}\" "
                f"[{pr.get('state')}, {pr.get('age_hours')}h old, "
                f"SLA {pr.get('sla_hours')}h] on thread "
                f"\"{str(pr.get('subject'))[:70]}\"")
        lines.append("You cannot deliver these yourself — client work is "
                     "not your call. Report them to Buddy.")
        out = "\n".join(lines)
    out = _verdict(out, late, notes, out)

    ledger_append({"event": "check", "tool": "check_open_client_promises",
                   "tier_name": "read-only", "detail": "",
                   "result": out[:200]})
    return out


CLIENT_WATCH_PROBE = "/usr/local/sbin/cumulus_client_watch.py"


def _client_digest(hours: int = 168) -> dict:
    """Read the client-conversation digest via the root-owned probe, or raise.

    NOT a direct import, and that is the whole point. This account cannot
    traverse /home/buddy (mode 750), so importing the app modules fails no
    matter what the file modes below that directory are -- which is exactly how
    all four of these checks shipped unable to run while looking installed.
    The sudoers file has documented that constraint since S63 for credentials;
    it was simply not applied here.

    The probe is root-owned, mode 755, outside anything this account can write,
    and returns a fixed JSON digest of counts and labels. Chosen over widening
    filesystem access: the agent gets an answer, never a filesystem.
    """
    r = _run(["sudo", "-n", "-u", "buddy", CLIENT_WATCH_PROBE, str(int(hours))],
             timeout=60)
    body = (r.stdout or "").strip()
    if not body:
        raise RuntimeError(
            f"probe produced no output (rc={r.returncode}): "
            f"{(r.stderr or '').strip()[:200]}")
    try:
        data = json.loads(body)
    except Exception as e:
        raise RuntimeError(f"probe output was not JSON ({e}): {body[:200]}")
    if data.get("error"):
        raise RuntimeError(data["error"])
    return data


CIRRUS_WATCH_URL = "https://cirrus.cirrustask.com/admin/client-watch"


def _cirrus_digest(hours: int = 168) -> dict:
    """The same digest, from CIRRUS. Raises if it cannot be read.

    S78. Every client-conversation check below used to answer for CUMULUS only,
    while com.cirrus.intake runs LIVE on CIRRUS against a DIFFERENT mailbox --
    so CIRRUS can answer a client entirely on its own and nothing was watching
    it. A check that silently covers one box of two is the same failure this
    project keeps paying for: a guard on one path and not its twin, which reads
    as covered.

    Uses `cirrus_watch_token`, scoped to this ONE route -- not the Time Machine
    token and not the main admin token. It cannot reach deploys or approvals.
    """
    import urllib.error
    import urllib.request

    token = _load_secrets()["cirrus_watch_token"]
    # Explicit User-Agent: Cloudflare in front of cirrus.cirrustask.com blocks
    # urllib's default, same as check_cirrus_timemachine already handles.
    req = urllib.request.Request(
        f"{CIRRUS_WATCH_URL}?hours={int(hours)}",
        headers={"User-Agent": "CUMULUS-supervisor/1.0", "X-API-Token": token})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode())
    if data.get("error"):
        raise RuntimeError(f"CIRRUS reported: {data['error']}")
    return data


def _both_boxes(hours: int, key: str):
    """(rows, notes) for one check across BOTH boxes, each row tagged.

    A box that cannot be read contributes a NOTE, never silence. If CIRRUS is
    unreachable the check says so in its own output rather than returning a
    confident CUMULUS-only "OK" -- the caller must be able to tell "both boxes
    are clean" from "one box is clean and the other did not answer".
    """
    rows, notes = [], []
    for box, fn in (("CUMULUS", _client_digest), ("CIRRUS", _cirrus_digest)):
        try:
            digest = fn(hours)
            if key in (digest.get("errors") or {}) or not isinstance(digest.get(key), list):
                raise ValueError("missing or incomplete check")
            for r in digest[key]:
                rows.append({**r, "_box": box})
        except Exception as e:
            notes.append(f"{box} UNREADABLE ({type(e).__name__})")
    return rows, notes


def _verdict(label: str, rows: list, notes: list, clean: str) -> str:
    """Shared shape: findings first, then any box that could not be read."""
    out = clean if not rows else label
    if notes:
        out += ("\n*** NOT A COMPLETE ANSWER — " + "; ".join(notes)
                + ". Treat these boxes as unchecked, not clean.")
    return out


def _unreadable(tool: str, e: Exception) -> str:
    """One phrasing for "this check did not run", used by all three folds.

    Kept separate from a clean result ON PURPOSE. Every silent outage this
    project has paid for looked like a check that could not run and said
    nothing -- indistinguishable, in a Telegram summary, from a check that ran
    and found nothing. These words are deliberately not reassuring.
    """
    out = (f"UNREADABLE: {tool} could not run ({e}). This is NOT a clean "
           f"result -- treat it as a check that did not happen.")
    ledger_append({"event": "check", "tool": tool, "tier_name": "read-only",
                   "detail": "", "result": out[:200]})
    return out


def check_duplicate_client_answers(hours: int = 168) -> str:
    """Did we send a client the same answer twice on one thread? Read-only.

    S78. On 2026-08-25 Bill asked a follow-up and was sent back the recap he
    already had, two seconds later. The subject-line defect that caused it is
    fixed; this watches the SYMPTOM, because a duplicate answer is what several
    different answer-path faults all look like from the client's chair.

    Reports only. Re-answering a client is a client send, and client sends are
    in your NEVER tier.
    """
    hits, notes = _both_boxes(hours, "duplicate_answers")
    if not hits:
        out = f"OK — no repeated answers on any client thread (both boxes, {hours}h)."
    else:
        lines = [f"{len(hits)} repeated client answer(s):"]
        for h in hits:
            lines.append(
                f"  • [{h.get('_box')}] {h['requester']} — {h['count']}x "
                f"{h['kind']} on \"{str(h.get('title') or h['thread'])[:70]}\" "
                f"({h['gap_hours']}h apart, last {h['last']})")
        lines.append("Do NOT re-answer or correct this yourself — report it.")
        out = "\n".join(lines)
    out = _verdict(out, hits, notes, out)

    ledger_append({"event": "check", "tool": "check_duplicate_client_answers",
                   "tier_name": "read-only", "detail": f"{hours}h",
                   "result": out[:200]})
    return out


def gap_key(row):
    """Only an exact intake occurrence can be assigned to an existing review."""
    identity = [row.get(k) for k in ("_box", "requester", "thread", "received", "kind")]
    if not all(isinstance(v, str) and v.strip() for v in identity):
        return None
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def check_thread_stalls(hours: int = 48) -> str:
    """Separate new review needs from queued work and assigned historical gaps."""
    stalls, notes = _both_boxes(hours, "stalled_threads")
    try:
        reviews = json.loads((_state_dir() / "thread-reviews.json").read_text())
        if not isinstance(reviews, dict):
            raise ValueError()
    except FileNotFoundError:
        reviews = {}
    except (ValueError, OSError):
        reviews = {}
        notes.append("Review index unreadable")
    waiting = [x for x in stalls if x.get("expected_reply") is not False]
    fresh = [x for x in waiting if reviews.get(gap_key(x)) != "cowork-review-open"]
    lines = [f"{len(fresh)} unassigned reply checks. "
             f"{len(stalls)-len(waiting)} queued jobs. "
             f"{len(waiting)-len(fresh)} already assigned to Cowork for local review."]
    for row in fresh:
        key = gap_key(row)
        lines.append(f"UNVERIFIED LEDGER GAP [{row.get('_box')}] "
                     f"review {(key or 'unknown')[:16]} age {row['age_hours']}h")
    if fresh:
        lines.append("Request one local mail review per new ID. No client contact.")
    lines.append("Queued jobs and assigned reviews are informational. Omit them from "
                 "alerts and guidance. Delivery remains unknown. Report independent "
                 "blocked requests and unreadable checks separately.")
    out = _verdict("", [], notes, "\n".join(lines))

    ledger_append({"event": "check", "tool": "check_thread_stalls",
                   "tier_name": "read-only", "detail": f"{hours}h",
                   "result": out[:200]})
    return out


def check_high_value_field_overwrites(hours: int = 168) -> str:
    """Was a researched fact on a lead the client is working overwritten?

    S78. A bulk directory job replaced the researched board president of a
    warm, tier-A lead with a same-named association's officer from another
    county, and the dry run reported "0 ambiguous". Mailing that board would
    have reached a stranger.

    ESCALATE, NEVER REVERT. Which of two values is correct is a judgment call
    about client data, and that is not yours to make -- report the old and new
    values so a human can decide.
    """
    hits, notes = _both_boxes(hours, "high_value_overwrites")
    if not hits:
        out = (f"OK — no researched field on a warm-or-better lead was "
               f"overwritten on either box in the last {hours}h.")
    else:
        lines = [f"{len(hits)} overwrite(s) of a researched field on a "
                 f"warm-or-better lead:"]
        for h in hits:
            lines.append(f"  • [{h.get('_box')}] {h['name']} [{h['lead_state']}] "
                         f"{h['field']}: \"{h['old']}\" -> \"{h['new']}\" "
                         f"({h['occurred_at']})")
        lines.append("Report only. Do NOT revert — which value is right is a "
                     "judgment call about client data, not your call.")
        out = "\n".join(lines)
    out = _verdict(out, hits, notes, out)

    ledger_append({"event": "check", "tool": "check_high_value_field_overwrites",
                   "tier_name": "read-only", "detail": f"{hours}h",
                   "result": out[:200]})
    return out


def check_intake_health(stale_minutes: int = 40) -> str:
    """Is client intake actually WORKING on both boxes, or just running?

    S78, added because its absence cost a real outage. Intake is a KeepAlive
    loop on both boxes: the supervisor sees a live process and exit 0 whether
    the python inside it works or not. On 2026-08-25 CIRRUS intake was unable to
    process ANY client mail for an hour while `launchctl list` showed
    `336  0  com.cirrus.intake` -- healthy by every check that existed.

    `check_service_status` answers "is it up". That was never the question worth
    asking. This one reads the log the loop already writes and answers "when did
    it last COMPLETE a poll" -- and the loop was already logging
    `intake.py failed (exit 1), will retry next cycle` on every failure. The
    signal was on disk the whole time. Nothing read it.

    A stale intake means client mail is arriving and being silently ignored.
    Report it; you cannot fix a deploy.
    """
    rows, notes = [], []
    for box, fn in (("CUMULUS", _client_digest), ("CIRRUS", _cirrus_digest)):
        try:
            h = (fn() or {}).get("intake_health")
            if not h:
                notes.append(f"{box} returned no intake_health")
                continue
            rows.append({**h, "_box": box})
        except Exception as e:
            notes.append(f"{box} UNREADABLE ({type(e).__name__})")

    bad = [r for r in rows if r.get("stale") or r.get("recent_failures")
           or (r.get('handoffs') or {}).get('attention') or r.get('open_request_tickets')]
    if not rows:
        out = "UNREADABLE: no box reported intake health. NOT a clean result."
    elif not bad:
        # Name the boxes that ACTUALLY answered. The first version said "both
        # boxes" unconditionally and then listed one, which is the precise shape
        # of claim this whole check exists to stop.
        ages = ", ".join(f"{r['_box']} {r['age_minutes']}m ago" for r in rows)
        who = " and ".join(sorted(r["_box"] for r in rows))
        out = f"OK — intake polling normally on {who} ({ages})."
    else:
        lines = ["Intake is UP but may not be WORKING:"]
        for r in bad:
            lines.append(
                f"  • [{r['_box']}] last completed poll {r.get('age_minutes')}m ago"
                f"{' — STALE' if r.get('stale') else ''}"
                f"{', ' + str(r['recent_failures']) + ' recent loop failure(s)' if r.get('recent_failures') else ''}"
                f" (last: {r.get('last_poll')})")
        for r in rows:
            for h in (r.get('handoffs') or {}).get('attention', []):
                lines.append(f"[{r['_box']}] request {h['id'][:12]}: {h['state']}; "
                             f"owner={h['owner']}; {h['next_action']}")
            for t in r.get('open_request_tickets', []):
                lines.append(f"[{r['_box']}] open ticket {t['id']}: full-mail evidence review needed")
        lines.append("Client mail may be arriving and being silently ignored. "
                     "Report it — a broken deploy is not yours to fix.")
        out = "\n".join(lines)
    out = _verdict(out, bad, notes, out)

    ledger_append({"event": "check", "tool": "check_intake_health",
                   "tier_name": "read-only", "detail": f"{stale_minutes}m",
                   "result": out[:200]})
    return out


def check_timers() -> str:
    """List all systemd timers with next/last-fire times. Read-only, no sudo."""
    r = _run(["systemctl", "list-timers", "--all", "--no-pager"])
    out = (r.stdout or r.stderr).strip()
    ledger_append({"event": "check", "tool": "check_timers",
                   "tier_name": "read-only", "detail": "",
                   "result": f"{len(out.splitlines())} lines"})
    return out


def tail_journal(unit: str, lines: int = 40) -> str:
    """Tail recent journal output for a unit. Read-only — cumulus-supervisor
    is in the systemd-journal group, no sudo needed."""
    unit = _normalize_unit(unit)
    unit = JOB_UNITS.get(unit, unit)
    lines = max(1, min(int(lines), 200))
    if unit in FLEET_ALIASES:
        import pwd
        uid = str(pwd.getpwnam('buddy').pw_uid)
        r = _run(["journalctl", "_UID=" + uid, "_SYSTEMD_USER_UNIT=fleet-controller.service",
                  "-n", str(lines), "--no-pager"])
    else:
        r = _run(["journalctl", "-u", unit, "-n", str(lines), "--no-pager"])
    out = (r.stdout or r.stderr).strip()
    ledger_append({"event": "check", "tool": "tail_journal",
                   "tier_name": "read-only", "detail": f"{unit} (-n {lines})",
                   "result": f"{len(out.splitlines())} lines"})
    return out


def check_credentials_health() -> str:
    """Verify CUMULUS's credentials.json currently parses. Runs a fixed,
    root-owned probe script AS buddy via sudo (cumulus-supervisor can't
    read buddy's home tree directly) — see
    supervisor/root-scripts/cumulus_creds_health.py. Never sees or returns
    any credential VALUE, only ok/fail + key count."""
    r = _run(["sudo", "-n", "-u", "buddy",
              "/usr/local/sbin/cumulus_creds_health.py"])
    out = (r.stdout or r.stderr).strip()
    ok = r.returncode == 0
    ledger_append({"event": "check", "tool": "check_credentials_health",
                   "tier_name": "read-only", "detail": "",
                   "result": out})
    return out if ok else f"UNHEALTHY: {out}"


CIRRUS_TM_URL = "https://cirrus.cirrustask.com/admin/tm-status"
# Warn if the last successful attempt is older than this. TM's own schedule
# drifts a few minutes later each day (documented, expected) but should
# never go this long without a fresh attempt.
TM_STALE_HOURS = 36


def check_cirrus_timemachine() -> str:
    """Check CIRRUS's Time Machine backup health (S64). Calls CIRRUS's admin
    API over HTTPS with a token scoped to ONLY this one endpoint — never the
    main admin token, so this tool cannot reach deploys/approvals/anything
    else on CIRRUS. Read-only; makes no changes on either box."""
    import urllib.error
    import urllib.request
    from datetime import datetime, timezone

    try:
        token = _load_secrets()["cirrus_tm_token"]
    except Exception as e:
        result = f"FAILED: no cirrus_tm_token in secrets.json ({e})"
        ledger_append({"event": "check", "tool": "check_cirrus_timemachine",
                       "tier_name": "read-only", "detail": "", "result": result})
        return result

    try:
        # Explicit User-Agent required -- Cloudflare's bot protection in
        # front of cirrus.cirrustask.com blocks urllib's default UA (curl's
        # default sails through fine; confirmed live testing this). Same
        # fix already used by intake.py's telegram() and task_solver.py's
        # _fetch_is_feed() for the same reason.
        req = urllib.request.Request(
            f"{CIRRUS_TM_URL}?token={token}",
            headers={"User-Agent": "CUMULUS-supervisor/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.URLError as e:
        result = f"FAILED: could not reach CIRRUS tm-status ({e})"
        ledger_append({"event": "check", "tool": "check_cirrus_timemachine",
                       "tier_name": "read-only", "detail": "", "result": result})
        return result

    last_attempt = data.get("last_attempt")
    ok = data.get("last_result_ok")
    stale = False
    if last_attempt:
        try:
            dt = datetime.strptime(last_attempt, "%Y-%m-%d %H:%M:%S %z")
            stale = (datetime.now(timezone.utc) - dt).total_seconds() > TM_STALE_HOURS * 3600
        except ValueError:
            pass

    if ok and not stale:
        result = f"OK: last successful backup {last_attempt}"
    elif stale:
        result = f"STALE: last attempt {last_attempt} is over {TM_STALE_HOURS}h old"
    else:
        result = f"UNHEALTHY: last attempt {last_attempt}, result code {data.get('last_result')}"

    ledger_append({"event": "check", "tool": "check_cirrus_timemachine",
                   "tier_name": "read-only", "detail": "", "result": result})
    return result


# ── Reversible actions (TIER_AUTO) ───────────────────────────────────────────

def restart_service(unit: str) -> str:
    """Restart an allow-listed systemd unit via the scoped sudoers grant.
    TIER_AUTO per CUMULUS.md sec 4's reversible-action allowlist."""
    unit = _normalize_unit(unit)
    if unit not in ALLOWED_UNITS:
        result = f"REFUSED: {unit} not in ALLOWED_UNITS"
        ledger_append({"event": "action", "tool": "restart_service",
                       "tier_name": TIER_NAME[TIER_AUTO], "detail": unit,
                       "result": result})
        return result
    r = _run(["sudo", "-n", "systemctl", "restart", unit])
    result = "restarted" if r.returncode == 0 else f"FAILED: {(r.stderr or r.stdout).strip()}"
    ledger_append({"event": "action", "tool": "restart_service",
                   "tier_name": TIER_NAME[TIER_AUTO], "detail": unit,
                   "result": result})
    return result


def reset_failed(unit: str) -> str:
    """Clear a unit's failed state via the scoped sudoers grant.
    TIER_AUTO — same allowlist as restart_service."""
    unit = _normalize_unit(unit)
    if unit not in ALLOWED_UNITS:
        result = f"REFUSED: {unit} not in ALLOWED_UNITS"
        ledger_append({"event": "action", "tool": "reset_failed",
                       "tier_name": TIER_NAME[TIER_AUTO], "detail": unit,
                       "result": result})
        return result
    r = _run(["sudo", "-n", "systemctl", "reset-failed", unit])
    result = "cleared" if r.returncode == 0 else f"FAILED: {(r.stderr or r.stdout).strip()}"
    ledger_append({"event": "action", "tool": "reset_failed",
                   "tier_name": TIER_NAME[TIER_AUTO], "detail": unit,
                   "result": result})
    return result


def file_repair_ticket(unit: str, diagnosis: str) -> str:
    """S91: file a REPAIR TICKET for a unit you cannot fix by restarting, so the
    dev-loop can write an actual code fix. Call this when you have confirmed a
    failed unit, tried restart_service, and it failed AGAIN — i.e. the fault is
    in the code, not in the process being dead.

    This is the difference between telling Buddy and getting it fixed. On
    2026-08-31 cirrus-modelhealth failed on a 4-line code bug; every check and
    escalation here worked correctly and it still waited two days, because a
    restart cannot repair a deterministic defect and a Telegram is not a repair.

    `diagnosis` should carry what you already gathered — what the unit does,
    the failing line from tail_journal, what you tried and what it did. That
    text is what the dev-loop builds against, so a vague body produces a vague
    patch. Include the actual error, not a paraphrase of it.

    Nothing ships from this. The ticket is risk-classified; at most it becomes
    a patch that waits in `awaiting-confirm` for Buddy's one tap. Say in your
    record_summary that you filed it (S685: Telewarden lists it in his brief).
    """
    unit = _normalize_unit(unit)
    # T11 — namespace gate. The unit name reaches a script that writes to the
    # dev-loop's work queue, so it is matched against the same fixed set the
    # restart/reset tools use. Refuse rather than fall back to a default.
    if unit not in ticket_units():
        result = (f"REFUSED: '{unit}' is not on the repair-ticket unit list. "
                  f"Assigned to Cowork implementation review; no automatic repair authority.")
        ledger_append({"event": "action", "tool": "file_repair_ticket",
                       "tier_name": "refused", "detail": unit, "result": result})
        INCIDENT_ACTIONS.append({"owner": "Cowork", "unit": unit, "action": "implementation review", "evidence": result})
        return result
    body = (diagnosis or "").strip()
    if len(body) < 40:
        # A ticket with no evidence sends the dev-loop to patch a symptom.
        result = ("REFUSED: diagnosis too thin. Include what the unit does, the "
                  "failing line from tail_journal, and what you already tried.")
        ledger_append({"event": "action", "tool": "file_repair_ticket",
                       "tier_name": "refused", "detail": unit, "result": result})
        INCIDENT_ACTIONS.append({"owner": "Cowork", "unit": unit, "action": "implementation review", "evidence": result})
        return result

    # Argument-free by design: the payload goes on stdin so the sudoers grant is
    # an exact path match with no `*` wildcard. That file's own header calls
    # wildcard argument matching exploitable, and it is right.
    r = subprocess.run(
        ["sudo", "-n", "-u", "buddy", "/usr/local/sbin/cumulus_file_ticket.py"],
        input=json.dumps({"unit": unit, "diagnosis": body}),
        capture_output=True, text=True, timeout=60)
    out = (r.stdout or r.stderr).strip()
    if r.returncode != 0:
        result = f"FAILED to file ticket: {out[:200]}"
        ledger_append({"event": "action", "tool": "file_repair_ticket",
                       "tier_name": "auto", "detail": unit, "result": result})
        return result
    try:
        d = json.loads(out)
    except Exception:
        d = {}
    if d.get("error"):
        result = f"FAILED to file ticket: {d['error'][:200]}"
    elif d.get("status") == "queued":
        result = (f"filed {d.get('id','')} (tier {d.get('tier')} "
                  f"{d.get('tier_name','')}) — the dev-loop will build it and it "
                  f"will wait in awaiting-confirm for Buddy's tap.")
    else:
        # 'session' or 'refused' — dev_loop already told Buddy. Say so plainly
        # rather than implying a build is coming.
        result = (f"filed {d.get('id','')} as '{d.get('status','?')}' "
                  f"(tier {d.get('tier')} {d.get('tier_name','')}) — NOT auto-buildable; "
                  f"this one needs a working session with Buddy.")
    ledger_append({"event": "action", "tool": "file_repair_ticket",
                   "tier_name": "auto", "detail": unit, "result": result})
    INCIDENT_ACTIONS.append({"owner": "dev-loop" if d.get("status") == "queued" and not d.get("error") else "Cowork", "unit": unit, "action": "verify ticket outcome", "ticket_id": d.get("id"), "evidence": result})
    return result


INCIDENT_ACTIONS = []

ALERT_CONTEXT = ""  # stable incident-generation context, supplied by the run loop


@opus_approval.locked
def request_opus_upgrade(reason: str) -> str:
    """S64: ask Buddy's permission to use Opus for the rest of THIS reasoning
    pass onward — call this if a task genuinely seems to need deeper
    reasoning than you can give it, not as a routine choice. Sends Buddy a
    Telegram; if he replies "approve" within 2 hours, your NEXT invocation
    runs on Opus for exactly one pass, then reverts to Sonnet automatically.
    This pass itself still finishes on Sonnet — note in your summary that
    you're requesting an upgrade and will revisit next time you're woken."""
    import opus_approval
    text = opus_approval.create_opus_request(reason)
    if text is None:
        return "SUPPRESSED: an unanswered/unconsumed request already occupies the reply slot"
    try:
        result = send_telegram(text, kind="opus", via="request_opus_upgrade")
    except Exception:
        opus_approval.record_request_delivery(False)
        raise
    opus_approval.record_request_delivery(result == 'sent')
    ledger_append({"event": "action", "tool": "request_opus_upgrade",
                   "tier_name": "notify", "detail": reason[:120], "result": result})
    return result


@opus_approval.locked
def request_guidance(issue: str, question: str) -> str:
    """S65: ask Buddy for actual direction, not just a yes/no — call this
    ONLY when genuinely stuck: you've tried your allowed diagnostics/fixes
    (restart_service/reset_failed on the allowlist, the read-only checks),
    the problem persists, and you have no remaining tool that could address
    it. NOT for routine anomalies you can already report-and-move-on from
    via record_summary — this is for when you need a human decision. Sends
    Buddy a Telegram describing the issue and your question; his free-text
    reply (within 7 days) is read back to you at the START of your NEXT
    invocation, before you begin your checks. This pass itself still
    finishes without an answer — note in your summary that you've escalated
    and will act on Buddy's direction next time you're woken.

    S142: THE BAR IS HIGH. Escalate only when the decision is genuinely
    Buddy's: it commits over $25, it is irreversible/destructive or changes
    where data goes, or it is client-facing. Otherwise handle it or report it
    via record_summary. Your own cross-check contradicting an alert is an
    ANSWER, not a question. A defect you have no tool to reach is a
    file_repair_ticket, not this. An unanswered request re-fires on every wake
    and costs a reasoning pass each time -- see CLAUDE.md section 2."""
    import opus_approval
    contexts = ALERT_CONTEXT.split('|') if ALERT_CONTEXT else []
    matching = [c for c in contexts if c.split('@')[0].split(':')[-1].replace('.service','') in issue]
    context = '|'.join(matching) if matching else ALERT_CONTEXT + '|' + ' '.join(issue.lower().split())
    text = opus_approval.create_guidance_request(issue, question, context=context)
    if text is None:
        result = "SUPPRESSED: existing request or unchanged incident already asked; do not rephrase and resend"
        ledger_append({"event": "guidance-suppressed", "tool": "request_guidance",
                       "tier_name": "notify", "detail": "unchanged incident or busy reply slot", "result": result})
        return result
    try:
        result = send_telegram(text, kind="guidance", via="request_guidance")
    except Exception:
        opus_approval.record_request_delivery(False)
        raise
    opus_approval.record_request_delivery(result == 'sent')
    ledger_append({"event": "action", "tool": "request_guidance",
                   "tier_name": "notify", "detail": f"{issue[:80]} | {question[:80]}",
                   "result": result})
    return result


# ── Notify ────────────────────────────────────────────────────────────────────
# S685 (Buddy, 2026-11-25: "Only issues that can't be resolved by the local
# harness and LLM using the foundational models for help, should be sent to
# me."). The agent no longer has send_telegram. It ends a pass with
# record_summary, which writes the full summary to this ledger for Telewarden
# on CIRRUS; Telewarden cases it and lists it in the morning brief. Buddy is
# messaged by request_guidance / request_opus_upgrade (unchanged) and by
# alert_buddy, which is gated below. send_telegram stays as their transport.
#
# Fail-open, as telegram_outbox.hold() on the other boxes: Telewarden touches
# GATE_LEASE after each pass that read this ledger. A lease older than
# LEASE_MAX_S, or GATE_OFF present, means nobody is reading, so the summary is
# sent as before.
GATE_LEASE_NAME = "telewarden-lease"
GATE_OFF_NAME = "telegram-gate-off"
LEASE_MAX_S = 20 * 60            # Telewarden passes every 5 minutes
SUMMARY_MAX = 4000
ALERT_CLIENTS = {"bill", "alyssa", "aggie", "justin", "rob", "rcw"}
ALERT_REPEAT_S = 7 * 86400       # one alert per incident per week
ALERTS_PER_DAY = 2


def _state_dir() -> Path:
    import ledger as _l
    return Path(_l.STATE_DIR)


def _telewarden_reading() -> bool:
    try:
        d = _state_dir()
        if (d / GATE_OFF_NAME).exists():
            return False
        return time.time() - (d / GATE_LEASE_NAME).stat().st_mtime <= LEASE_MAX_S
    except OSError:
        return False


def _hold(text: str, tool: str, kind: str, why: str) -> bool:
    """Write one held notify row. False if it could not be written."""
    try:
        ledger_append({"event": "notify", "tool": tool, "tier_name": "held",
                       "kind": kind, "held": True, "detail": text[:80],
                       "summary": text, "result": "held: " + why})
        return True
    except Exception:
        return False


def record_summary(message: str) -> str:
    """S685: end-of-pass summary, recorded for Telewarden instead of sent.
    Sent to Buddy only when Telewarden is not reading (fail-open)."""
    text = str(message or "").strip()[:SUMMARY_MAX]
    if not text:
        return "REFUSED: empty summary"
    if _telewarden_reading() and _hold(text, "record_summary", "summary", "for Telewarden"):
        return ("recorded for Telewarden, not sent to Buddy. It opens a case per finding, "
                "tries a repair, and lists this summary in his morning brief.")
    result = send_telegram(text, kind="summary", via="record_summary")
    return (f"Telewarden is not reading this ledger (lease stale or gate off), so the "
            f"summary was sent to Buddy instead: {result}")


def _incident_key(s: str) -> str:
    s = str(s or "").lower().strip()
    for suffix in (".service", ".timer"):
        s = s[:-len(suffix)] if s.endswith(suffix) else s
    s = s[len("cirrus-"):] if s.startswith("cirrus-") else s
    return "".join(ch for ch in s if ch.isalnum())[:60]


def _load_alerts() -> dict:
    try:
        data = json.loads((_state_dir() / "alerted-incidents.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_alerts(data: dict) -> None:
    import os
    import tempfile
    d = _state_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".alerted-", dir=str(d))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, d / "alerted-incidents.json")
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def alert_buddy(message: str, incident: str, client: str) -> str:
    """S685: message Buddy directly about a NEW incident that affects a client
    now, which you could not fix and could not file as a repair ticket.
    Deterministic gate: anything else is recorded for Telewarden instead."""
    text = str(message or "").strip()[:SUMMARY_MAX]
    key = _incident_key(incident)
    who = str(client or "").strip().lower().split(" ")[0] if client else ""
    now = time.time()
    alerts = {k: v for k, v in _load_alerts().items()
              if isinstance(v, (int, float)) and now - v < ALERT_REPEAT_S}
    ticketed = [a for a in INCIDENT_ACTIONS if a.get("owner") == "dev-loop"
                and _incident_key(a.get("unit", "")) == key]
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    sent_today = sum(1 for v in alerts.values()
                     if time.strftime("%Y-%m-%d", time.localtime(v)) == today)
    why = (None if text and key and who in ALERT_CLIENTS else
           "alert_buddy needs a message, an incident name and the affected client "
           "(Bill, Alyssa, Aggie, Justin, Rob or RCW)")
    if why is None and key in alerts:
        why = ("this incident was already alerted on "
               + time.strftime("%m-%d %H:%M", time.localtime(alerts[key])))
    if why is None and ticketed:
        why = "a repair ticket is queued for it this pass; the ticket is the disposition"
    if why is None and sent_today >= ALERTS_PER_DAY:
        why = f"{ALERTS_PER_DAY} alerts already went to Buddy today"
    if why is not None:
        _hold(text or "(empty alert)", "alert_buddy", "alert", why)
        return ("HELD, not sent: " + why + ". Recorded for Telewarden. Put it in your "
                "record_summary as usual.")
    result = send_telegram(f"Skywarden alert ({who.capitalize() if who != 'rcw' else 'RCW'}): {text}",
                           kind="alert", via="alert_buddy")
    if result == "sent":
        alerts[key] = now
        try:
            _save_alerts(alerts)
        except OSError:
            pass
    return result


def send_telegram(message: str, kind: str = "notify", via: str = "") -> str:
    """Send a one-way notification to Buddy via the existing shared bot
    token. Token is read here, server-side, and never returned to the
    caller — the LLM only ever sees 'sent'/'FAILED: ...'. S685: no longer an
    agent tool; the transport for requests, alerts and fail-open summaries.
    The ledger row keeps the full text for Telewarden; `tool` stays
    send_telegram for every real send (runner/skywarden_evidence.py counts it)."""
    message = str(message or "")
    secrets = _load_secrets()
    token = secrets.get("telegram_bot_token", "")
    chat_id = secrets.get("telegram_user_id", "")
    if not token or not chat_id:
        result = "FAILED: telegram creds missing from secrets.json"
        ledger_append({"event": "notify", "tool": "send_telegram", "kind": kind, "via": via,
                       "tier_name": "notify", "detail": message[:80],
                       "summary": message[:SUMMARY_MAX], "result": result})
        return result
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = json.dumps({"chat_id": chat_id, "text": message[:4000]}).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            reply = json.loads(resp.read())
        receipt = reply.get("result") if isinstance(reply, dict) else None
        confirmed = (isinstance(reply, dict) and reply.get("ok") is True and
                     isinstance(receipt, dict) and type(receipt.get("message_id")) is int and
                     receipt["message_id"] > 0)
        result = "sent" if confirmed else "FAILED: telegram response unconfirmed"
    except (OSError, ValueError, TypeError):
        # Network errors can contain request URLs and credentials. Never return
        # or ledger their raw text, nor mistake an invalid response for delivery.
        result = "FAILED: telegram transport or response error"
    ledger_append({"event": "notify", "tool": "send_telegram", "kind": kind, "via": via,
                   "tier_name": "notify", "detail": message[:80],
                   "summary": message[:SUMMARY_MAX], "result": result})
    return result


# ── selftest ──────────────────────────────────────────────────────────────────
def selftest() -> bool:
    """S81. ALLOWED_UNITS is authority to act on a live box, and until today
    nothing checked it against the sudoers grant it is required to mirror."""
    import re as _re
    checks = []

    def ck(name, cond):
        checks.append((name, bool(cond)))

    # The sudoers file ships beside this module in the repo; in the deployed
    # /opt tree it does not (provision excludes *.sudoers), so fall back to the
    # installed copy and SKIP LOUDLY if neither is readable rather than passing.
    src = None
    for cand in (Path(__file__).resolve().parent / "cumulus-supervisor.sudoers",
                 Path("/etc/sudoers.d/cumulus-supervisor")):
        try:
            src = cand.read_text()
            break
        except OSError:
            continue
    if src is None:
        print("  SKIP sudoers not readable from here — allowlist NOT verified.")
        print("       (that is a gap, not a pass; run this where one copy exists)")
    else:
        for verb in ("restart", "reset-failed"):
            granted = set(_re.findall(
                r"/usr/bin/systemctl\s+" + _re.escape(verb) + r"\s+(\S+?)[,\s\\]", src))
            missing = sorted(ALLOWED_UNITS - granted)
            extra = sorted(granted - ALLOWED_UNITS)
            # missing => restart_service passes its own check and sudo refuses.
            # extra   => the agent holds authority nothing in code intends.
            ck(f"every ALLOWED_UNIT has a sudoers `{verb}` grant (missing: {missing})",
               not missing)
            ck(f"no sudoers `{verb}` grant beyond ALLOWED_UNITS (extra: {extra})",
               not extra)

    # Buddy's 2026-08-27 decision, pinned so a later edit has to be deliberate.
    for u in ("cirrus-offer.service", "cloudflared.service"):
        ck(f"{u} is restartable (Buddy, 2026-08-27)", u in ALLOWED_UNITS)

    # The line that matters most: a oneshot that EMAILS A CLIENT must not be
    # auto-restartable, because a restart re-runs the send.
    for u in ("entity-kb-weekly-digest.service", "cumulus-daily-brief.service",
              "opportunity-scout.service", "halftime-catalogue.service",
              "halftime-routing.service"):
        ck(f"{u} is NOT auto-restartable (oneshot: a restart re-runs the job)",
           u not in ALLOWED_UNITS)

    # S91 — file_repair_ticket is the first tool here that WRITES anything, so
    # its gates are checked, not assumed. Every refusal below returns before any
    # subprocess call, so these run off-box too.
    #
    # T32: a selftest must never write to a live path. These refusals ledger,
    # and the ledger is /opt/cumulus-supervisor/state — so point it at a
    # tempdir for the duration and put it back afterwards.
    import ledger as _ledger
    import tempfile as _tempfile
    _saved = (_ledger.STATE_DIR, _ledger.LEDGER_JSONL, _ledger.LEDGER_MD)
    with _tempfile.TemporaryDirectory() as _td:
        _ledger.STATE_DIR = Path(_td)
        _ledger.LEDGER_JSONL = Path(_td) / "ledger.jsonl"
        _ledger.LEDGER_MD = Path(_td) / "CHANGES.md"
        try:
            ck("file_repair_ticket refuses a unit outside the allowlist",
               file_repair_ticket("sshd.service", "x" * 80).startswith("REFUSED"))
            ck("file_repair_ticket refuses a path/injection in the unit name",
               file_repair_ticket("../../etc/passwd", "x" * 80).startswith("REFUSED"))
            ck("file_repair_ticket refuses a diagnosis too thin to build against",
               file_repair_ticket("cirrus-modelhealth.service", "it broke")
               .startswith("REFUSED"))
            # Prove the redirect actually took, rather than assuming it. If the
            # patch silently missed, these refusals just wrote to the LIVE
            # ledger and this check is the only thing that would notice.
            ck("...and those refusals ledgered to the TEMP path, not the live one",
               _ledger.LEDGER_JSONL.exists()
               and _ledger.LEDGER_JSONL.read_text().count("file_repair_ticket") == 3)
        finally:
            _ledger.STATE_DIR, _ledger.LEDGER_JSONL, _ledger.LEDGER_MD = _saved
    if src is not None:
        # The grant must exist, and must NOT carry a wildcard: this file's own
        # header calls sudoers wildcard argument matching exploitable, which is
        # why the script takes no arguments at all.
        tik = [ln for ln in src.splitlines()
               if "cumulus_file_ticket.py" in ln and not ln.lstrip().startswith("#")]
        ck("sudoers grants the repair-ticket filer", bool(tik))
        ck("...with NO wildcard argument match",
           bool(tik) and not any("*" in ln for ln in tik))
        # The trailing "" is what actually restricts the grant to zero
        # arguments. A bare path in sudoers permits ANY arguments — measured on
        # cumulus1, 2026-09-01, where `... .py extra-arg` was allowed by sudo
        # and stopped only by the script's own argv check. Without this
        # assertion the grant could silently widen back to that.
        ck('...and is pinned to NO arguments with a trailing ""',
           bool(tik) and all(ln.rstrip().endswith('""') for ln in tik))

    # S167: this used to read `"not in ALLOWED_UNITS" in (...doc__...) or True`
    # -- `or True` makes a check that cannot fail, which manufactures
    # confidence in the very gate this file exists to prove. Assert the real
    # refusal path instead, inside the same tempdir-ledger redirect as the
    # file_repair_ticket refusals above (a refusal ledgers before returning,
    # so without the redirect this writes to the LIVE ledger off-box -- T32).
    import ledger as _ledger2
    import tempfile as _tempfile2
    _saved2 = (_ledger2.STATE_DIR, _ledger2.LEDGER_JSONL, _ledger2.LEDGER_MD)
    with _tempfile2.TemporaryDirectory() as _td2:
        _ledger2.STATE_DIR = Path(_td2)
        _ledger2.LEDGER_JSONL = Path(_td2) / "ledger.jsonl"
        _ledger2.LEDGER_MD = Path(_td2) / "CHANGES.md"
        try:
            ck("restart_service refuses a unit outside the allowlist",
               restart_service("sshd.service").startswith("REFUSED"))
            ck("reset_failed refuses a unit outside the allowlist",
               reset_failed("sshd.service").startswith("REFUSED"))
        finally:
            _ledger2.STATE_DIR, _ledger2.LEDGER_JSONL, _ledger2.LEDGER_MD = _saved2
    ck("_normalize_unit appends .service", _normalize_unit("cirrus-api") == "cirrus-api.service")
    ck("a job name whose unit is named differently resolves for the read-only checks",
       JOB_UNITS[_normalize_unit("foundationrenewalcumulus")] == "foundation-renewal.service")
    ck("_normalize_unit leaves a full name alone",
       _normalize_unit("cloudflared.service") == "cloudflared.service")

    bad = 0
    for name, ok in checks:
        print(("  ok   " if ok else "  FAIL ") + name)
        bad += 0 if ok else 1
    print()
    print("all tools selftests passed" if not bad else f"{bad} FAILED")
    return bad == 0


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        raise SystemExit(0 if selftest() else 1)
