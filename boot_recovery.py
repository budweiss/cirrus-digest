#!/usr/bin/env python3
"""
boot_recovery.py  (S695, 2026-11-28) -- after a boot, prove the box came back and
nothing the downtime missed is left undone
===============================================================================
Buddy, 11-28: "there was power outage causing the server to go down unexpectly.
thinking we should have a start up routine to make sure everything comes up
correctly and we go back and check for any missed requests durning the downtime"
Audit of that outage: docs/evaluations/s695-boot-recovery/README.md in the Cowork repo.

One run per boot on CUMULUS1, CUMULUS2 (systemd unit cowork-boot-recovery) and
CIRRUS (LaunchDaemon com.cirrus.bootrecovery):
  1. wait, bounded, for DNS, the other boxes, the user manager and the keys file;
  2. every enabled unit or daemon we installed is up (or its last run succeeded);
  3. scheduled runs due while the box was down: systemd's Persistent= timers fire
     at boot and are checked to finish; a skipped run (launchd skips every calendar
     job missed while the Mac was off) is re-run only when listed in CATCHUP and
     its next run is not close, otherwise reported with its next run;
  4. client mail since the box was last alive is matched to intake's ledger
     (headers only, mailbox opened read-only); bot commands since boot are counted;
  5. one summary, held for Telewarden (telegram_outbox.hold, job boot_recovery).
     Lines that need action become Telewarden cases; Buddy hears only if one
     cannot be fixed. With no fresh lease after LEASE_WAIT_S, the summary is sent
     by Telegram only if a line needs action, else it stays in the log.
On CUMULUS1 it then writes /run/cowork-boot-recovery/settled; Skywarden's unit
waits for that (at most 20 min after boot) so its first pass reads a caught-up
ledger with a fresh lease. On 11-27 it ran 90 s after boot, flagged ~20 jobs that
were still catching up, and its summary went out by Telegram.
CUMULUS2 has no Telegram path, so it keeps its summary in logs/boot-recovery/.
CUMULUS1 checks its model server and reads that summary over the private link with
a key that can do nothing else (S696, C2_READ below).

  python3 boot_recovery.py             the boot run
  python3 boot_recovery.py --dry-run   read-only: no re-runs, nothing held or sent
  python3 boot_recovery.py --dry-run --since "2026-11-26 18:29"   simulate a downtime
  python3 boot_recovery.py --auto      CIRRUS daemon: heartbeat, or the boot run once per boot
"""
from __future__ import annotations

import json
import os
import platform
import plistlib
import re
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "logs" / "boot-recovery"
SETTLED = Path("/run/cowork-boot-recovery/settled")
DARWIN = platform.system() == "Darwin"
WAIT_S = 600            # DNS, peers, keys file, user manager
SETTLE_S = 1200         # boot-time catch-up runs are waited for until boot + this
LEASE_WAIT_S = 900      # Telewarden renews its lease every 5 min once both boxes are up
SOON_H = 2              # a skipped job whose next run is this close is left to it
TELEGRAM_KEEP_H = 24    # Bot API getUpdates: updates are not kept longer than 24 hours
PRIVATE = re.compile(r"(?i)stock|personal")       # never re-run, never named (Telewarden)
HB_AFTER_BOOT = "heartbeat newer than this boot"   # CIRRUS: a second boot run (S697)
OURS = ("/etc/systemd/system/", str(Path.home() / ".config/systemd/user/"))

# CATCHUP: skipped runs that are safe to start late (idempotent, no client message).
HOSTS = {
    "cumulus1": {"peers": {"CIRRUS": ("192.168.0.202", 22), "CUMULUS2": ("192.168.100.11", 22)},
                 "keys": "/dev/shm/", "intake": "cumulus-research",
                 "extra": ("ssh.service", "tailscaled.service"),
                 # approval-expiry watch; auto-update DRY RUN; cloudflared update.
                 # Not persistent, so all three were skipped 11-27 and Skywarden
                 # called them overdue for 31-42 h.
                 "catchup": {"cirrus-billwatch-approvals.service", "cirrus-autoupdate.service",
                             "cirrus-cloudflaredupdate.service"}},
    "cumulus2": {"peers": {"CUMULUS1": ("192.168.100.10", 22)}, "keys": None, "intake": None,
                 "extra": ("ssh.service", "tailscaled.service"),
                 "catchup": {"cowork-autoupdate.service"}},           # auto-update DRY RUN
    "cirrus": {"peers": {"CUMULUS1": ("192.168.0.204", 22)}, "keys": "", "intake": "gmail-research",
               "extra": (),
               # read-only health check; state pull from CUMULUS1; cloudflared update.
               # foundationrenewal(auto) are renewal_recovery.py's, never started here.
               "catchup": {"com.cirrus.modelhealth", "com.cirrus.cumulusstatepull",
                           "com.cirrus.cloudflaredupdate"},
               "owned": {"com.cirrus.foundationrenewal", "com.cirrus.foundationrenewalauto"}},
}


def sh(args, timeout=60):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 124, ""


def hhmm(t):
    return datetime.fromtimestamp(t).strftime("%m-%d %H:%M")


def host_name():
    return "cirrus" if DARWIN else socket.gethostname().split(".")[0].lower()


def boot_time():
    if DARWIN:
        return int(re.search(r"sec = (\d+)", sh(["sysctl", "-n", "kern.boottime"])[1])[1])
    for line in open("/proc/stat"):
        if line.startswith("btime"):
            return int(line.split()[1])
    raise RuntimeError("no btime")


def boot_id():
    """The kernel's id for this boot. S697: the boot time in seconds is not one. On 12-01
    CIRRUS's clock was stepped -1.0 s and +1.0 s just after boot, kern.boottime moved by a
    second, and the 08:26 tick took the same boot for a new one."""
    if DARWIN:
        return sh(["sysctl", "-n", "kern.bootsessionuuid"])[1].strip() or f"btime {boot_time()}"
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def last_alive(boot):
    """When the box was last seen alive before this boot: (epoch, source)."""
    if DARWIN:
        hb = STATE / "heartbeat"
        if hb.exists() and hb.stat().st_mtime < boot:
            return hb.stat().st_mtime, "heartbeat"
        if hb.exists():     # only this daemon touches it, so this boot was already handled
            return boot, HB_AFTER_BOOT
    else:
        try:
            prev = [b for b in json.loads(sh(["journalctl", "--list-boots", "--no-pager", "-o", "json"])[1])
                    if b.get("index") == -1]
            if prev:
                return int(prev[0]["last_entry"]) / 1e6, "journal"
        except (ValueError, KeyError, TypeError):
            pass
    return boot - 86400, "unknown, assumed 24 h"


# ── 1. wait ───────────────────────────────────────────────────────────────────
def tcp_ok(addr, port):
    try:
        with socket.create_connection((addr, port), timeout=4):
            return True
    except OSError:
        return False


def dns_ok():
    try:
        socket.getaddrinfo("api.telegram.org", 443)
        return True
    except OSError:
        return False


def keys_ok(cfg):
    path = HERE / "config" / "credentials.json"
    try:
        json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return os.path.realpath(path).startswith(cfg["keys"])


def wait_ready(cfg, deadline):
    t0, ready = time.time(), {}
    checks = {"DNS": dns_ok}
    for name, addr in cfg["peers"].items():
        checks[name] = lambda a=addr: tcp_ok(*a)
    if cfg["keys"] is not None:
        checks["keys file"] = lambda: keys_ok(cfg)
    if not DARWIN:
        checks["user manager"] = lambda: sh(["systemctl", "--user", "show-environment"], 10)[0] == 0
    while True:
        for name in list(checks):
            if checks[name]():
                ready[name] = round(time.time() - t0)
                del checks[name]
        if not checks or time.time() >= deadline:
            break
        time.sleep(10)
    return {**ready, **{n: None for n in checks}}


# ── 2/3. systemd ──────────────────────────────────────────────────────────────
def show(names, user, props):
    """systemctl show for many units -> {unit: {prop: value}}, times as epoch seconds."""
    out = {}
    for i in range(0, len(names), 40):
        chunk = names[i:i + 40]
        _, text = sh(["systemctl"] + (["--user"] if user else []) + ["show", "--no-pager",
                     "-p", "Id," + ",".join(props)] + chunk)
        for block in text.split("\n\n"):
            row = dict(l.split("=", 1) for l in block.splitlines() if "=" in l)
            if row.get("Id"):
                out[row["Id"]] = row
    return out


def epoch(v):
    """'Sat 2026-11-28 05:50:11 EST' (systemctl show, local time) -> epoch; '' / 'n/a' -> 0."""
    m = re.match(r"\w+ (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", v or "")
    return time.mktime(datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").timetuple()) if m else 0


def enabled_units(cfg, user):
    _, text = sh(["systemctl"] + (["--user"] if user else []) + ["list-unit-files", "--type=service,timer",
                 "--state=enabled", "--no-legend", "--plain", "--no-pager"])
    names = [l.split()[0] for l in text.splitlines() if l.split() and "@" not in l.split()[0]]
    rows = show(names, user, ("FragmentPath", "ActiveState", "SubState", "Type", "Result", "ConditionResult"))
    return {n: r for n, r in rows.items() if r.get("FragmentPath", "").startswith(OURS) or n in cfg["extra"]}


def unit_problem(name, r):
    if r.get("ConditionResult") == "no":
        return None
    if name.endswith(".timer"):
        return None if r["ActiveState"] == "active" else f"{r['ActiveState']}"
    if r.get("Type") == "oneshot":
        return None if r.get("Result") in ("success", "") else f"{r['ActiveState']} ({r['Result']})"
    if r["ActiveState"] in ("active", "activating", "reloading"):
        return None
    return f"{r['ActiveState']} ({r.get('Result')})"


def due_systemd(spec, start, end):
    """First elapse of an OnCalendar spec after start, if it is before end."""
    _, out = sh(["systemd-analyze", "calendar", f"--base-time=@{int(start)}", spec], 15)
    m = re.search(r"\(in UTC\): \w+ (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC", out)
    if not m:
        return None
    t = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    return t if t < end else None


def systemd_missed(start, boot, user):
    """Calendar timers with a run due in [start, boot) -> list of dicts."""
    _, text = sh(["systemctl"] + (["--user"] if user else []) + ["list-units", "--type=timer", "--all",
                 "--no-legend", "--plain", "--no-pager"])
    timers = [l.split()[0] for l in text.splitlines() if l.split()]
    rows = show(timers, user, ("TimersCalendar", "Persistent", "LastTriggerUSec", "NextElapseUSecRealtime",
                               "Unit", "UnitFileState", "FragmentPath"))
    out = []
    for t, r in rows.items():
        if r.get("UnitFileState") != "enabled" or not r.get("FragmentPath", "").startswith(OURS):
            continue
        dues = [d for s in re.findall(r"OnCalendar=([^;]+?) ;", r.get("TimersCalendar", ""))
                for d in [due_systemd(s.strip(), start, boot)] if d]
        if dues:
            out.append({"job": r["Unit"], "due": min(dues), "persistent": r.get("Persistent") == "yes",
                        "ran": epoch(r.get("LastTriggerUSec")) >= boot,
                        "next": epoch(r.get("NextElapseUSecRealtime")), "user": user})
    return out


def systemd_state(job):
    r = show([job["job"]], job["user"], ("ActiveState", "Result", "ExecMainStatus", "ExecMainStartTimestamp"))
    return r.get(job["job"], {})


def systemd_start(job):
    base = ["systemctl", "--user"] if job["user"] else ["sudo", "-n", "systemctl"]
    return sh(base + ["start", "--no-block", job["job"]], 30)[0] == 0


# ── 2/3. launchd (CIRRUS) ─────────────────────────────────────────────────────
def cal_hits(cals, start, end, first_only=False):
    """StartCalendarInterval times in (start, end), local time, minute steps.
    A missing key is a wildcard, as in launchd.plist(5)."""
    cals = [cals] if isinstance(cals, dict) else list(cals or [])
    t = datetime.fromtimestamp(start).replace(second=0, microsecond=0) + timedelta(minutes=1)
    stop = datetime.fromtimestamp(min(end, start + 8 * 86400))
    hits = []
    while t < stop:
        for c in cals:
            if (c.get("Minute", t.minute) == t.minute and c.get("Hour", t.hour) == t.hour
                    and c.get("Day", t.day) == t.day and c.get("Month", t.month) == t.month
                    and ("Weekday" not in c or c["Weekday"] % 7 == t.isoweekday() % 7)):
                hits.append(t.timestamp())
                if first_only:
                    return hits
                break
        t += timedelta(minutes=1)
    return hits


def launchd_jobs():
    disabled = set(re.findall(r'"([^"]+)" => (?:true|disabled)', sh(["launchctl", "print-disabled", "system"])[1]))
    jobs = []
    for p in sorted(Path("/Library/LaunchDaemons").glob("com.cirrus.*.plist")):
        try:
            pl = plistlib.loads(p.read_bytes())
        except Exception:                        # noqa: BLE001 -- reported, never fatal
            jobs.append({"label": p.stem, "problem": "plist unreadable"})
            continue
        label = pl.get("Label", p.stem)
        if label in disabled or label == "com.cirrus.bootrecovery":
            continue
        jobs.append(dict(launchd_state(label), label=label, plist=pl))
    return jobs


def launchd_state(label):
    rc, out = sh(["launchctl", "print", "system/" + label], 15)
    info = {"loaded": rc == 0}
    for key in ("state", "runs", "last exit code"):
        m = re.search(r"^\s*%s = (.+)$" % key, out, re.M)
        info[key] = m[1].strip() if m else ""
    return info


def launchd_problem(j):
    if j.get("problem"):
        return j["problem"]
    if not j["loaded"]:
        return "not loaded"
    if j["plist"].get("KeepAlive") is True:      # an exit before the restart is history (S626: the
        return None if j["state"] == "running" else f"{j['state']} (kept alive)"   # bot races the keys file)
    if j["runs"] not in ("", "0") and j["last exit code"] not in ("0", "(never exited)", ""):
        return f"last exit code {j['last exit code']}"
    return None


# ── 4. requests ───────────────────────────────────────────────────────────────
def mail_since(label, start):
    """Allowlisted client mail with INTERNALDATE >= start: [(epoch, client, message_id)]."""
    import email.utils
    import imaplib
    os.environ["INTAKE_ACCOUNT_LABEL"] = label
    sys.path.insert(0, str(HERE))
    from intake import CONFIG_PATH, CREDS_PATH, load_allowlist, load_json
    from runtime_config import load_sources
    allow = load_allowlist()
    acct = next(a for a in load_sources(CONFIG_PATH)["email"]["accounts"] if a.get("label") == label)
    password = (load_json(CREDS_PATH) or {}).get(acct.get("credential_key", ""), "")
    imap = imaplib.IMAP4_SSL(acct["imap_server"], acct.get("imap_port", 993), timeout=60)
    try:
        imap.login(acct["address"], password)
        if imap.select('"[Gmail]/All Mail"', readonly=True)[0] != "OK":
            imap.select("INBOX", readonly=True)
        since = datetime.fromtimestamp(start - 86400).strftime("%d-%b-%Y")
        uids = imap.uid("SEARCH", None, "SINCE", since)[1][0].split()[-400:]
        found = []
        for i in range(0, len(uids), 100):
            _, data = imap.uid("FETCH", b",".join(uids[i:i + 100]),
                               "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM MESSAGE-ID)])")
            for part in data:
                if not isinstance(part, tuple):
                    continue
                when = time.mktime(imaplib.Internaldate2tuple(part[0]))
                head = part[1].decode("utf-8", "replace")
                frm = re.search(r"(?im)^from:(.*(?:\r?\n[ \t].*)*)", head)
                mid = re.search(r"(?im)^message-id:\s*(\S+)", head)
                addr = email.utils.parseaddr(frm[1] if frm else "")[1].lower()
                if when >= start - 600 and addr in allow:
                    found.append((when, allow[addr]["name"], mid[1] if mid else ""))
        return sorted(found)
    finally:
        try:
            imap.logout()
        except Exception:                        # noqa: BLE001
            pass


def request_lines(cfg, start, boot):
    lines, problems = [], []
    try:
        mail = mail_since(cfg["intake"], start)
    except Exception as e:                       # noqa: BLE001 -- report, never crash the boot run
        return [], [f"⚠ client mail since {hhmm(start)} could not be listed ({type(e).__name__})"]
    try:
        seen = set(json.loads((HERE / "config/intake_state.json").read_text()).get("seen_message_ids", []))
    except (OSError, ValueError):
        seen = set()
    db = HERE / "data/intake-lifecycle/requests.sqlite3"
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True) if db.exists() else None
    for when, client, mid in mail:
        row = None
        if con is not None and mid:
            row = con.execute("SELECT id, state FROM requests WHERE payload LIKE ? ORDER BY created DESC",
                              (f"%{mid}%",)).fetchone()
        tag = f"{client} mail of {hhmm(when)}" + (" (during the downtime)" if when < boot else "")
        if row and row[1] in ("sent_verified", "noted"):
            lines.append(f"{tag}: request {row[0][:12]} {row[1]}")
        elif row:
            problems.append(f"⚠ {tag}: request {row[0][:12]} is {row[1]}, not answered yet")
        elif mid in seen:
            lines.append(f"{tag}: read by intake, no request opened")
        elif time.time() - when > 900:
            problems.append(f"⚠ {tag} was not picked up by intake")
        else:
            lines.append(f"{tag}: arrived in the last 15 min, intake has not polled it yet")
    if con is not None:
        con.close()
    if not mail:
        lines.append(f"No client mail since {hhmm(start)}.")
    return lines, problems


def telegram_line(start, boot):
    lost_until = boot - TELEGRAM_KEEP_H * 3600
    n = 0
    try:
        for line in (HERE / "logs/bot.log").read_text(errors="replace").splitlines()[-5000:]:
            m = re.match(r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] Command from", line)
            if m and datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").timestamp() >= boot:
                n += 1
    except OSError:
        return None
    text = f"Bot commands since boot: {n}."
    if lost_until > start:
        text += (f" Telegram keeps bot messages {TELEGRAM_KEEP_H} h, so any sent {hhmm(start)}"
                 f" to {hhmm(lost_until)} are gone; check with Buddy.")
    return text


def cumulus2_model(deadline):
    t0 = time.time()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while True:
        try:
            with opener.open("http://192.168.100.11:8000/v1/models", timeout=6) as r:
                if json.load(r).get("data"):
                    return f"CUMULUS2 model server answering ({round(time.time() - t0)} s)."
        except Exception:                        # noqa: BLE001
            pass
        if time.time() >= deadline:
            return "⚠ CUMULUS2 model server unreachable over the private link"
        time.sleep(15)


# S696: CUMULUS2's authorized_keys pins this key to from="192.168.100.10" (the private
# link), restrict, and a forced command that prints "boot <btime> written <mtime>"
# and then its last-summary.txt. Whatever command is asked for, that is all it runs.
C2_READ = ["ssh", "-n", "-T", "-i", str(Path.home() / ".ssh" / "boot_recovery_c2"),
           "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "ConnectTimeout=8", "buddy@192.168.100.11"]


def c2_read(rc, out, start):
    """The forced command's output -> (final, info lines, problem lines). Not final while
    CUMULUS2 rebooted in this downtime and its boot run has not written a summary yet."""
    head, _, body = out.partition("\n")
    m = re.fullmatch(r"boot (\d+) written (\d+)", head.strip())
    if rc != 0 or not m:
        return False, [], [f"⚠ CUMULUS2's boot summary unreadable over the private link (ssh exit {rc})"]
    boot, written = int(m[1]), int(m[2])
    if written < boot:
        return False, [], [f"⚠ CUMULUS2 has no boot summary yet for its boot at {hhmm(boot)}"]
    if boot < start:                             # it stayed up: its summary is of an older boot
        return True, [f"CUMULUS2 stayed up (booted {hhmm(boot)}), so it has no new boot summary."], []
    warns = ["⚠ CUMULUS2: " + l.lstrip("⚠️ ").strip() for l in body.splitlines() if l.startswith("⚠")]
    info = (f"CUMULUS2's own boot summary (booted {hhmm(boot)}, written {hhmm(written)}): "
            + (f"{len(warns)} line(s) below." if warns else "everything checked is up."))
    return True, [info], warns


def cumulus2_summary(deadline, start):
    while True:
        final, info, probs = c2_read(*sh(C2_READ, 30), start)
        if final or time.time() >= deadline:
            return info, probs
        time.sleep(30)


# ── 5. deliver ────────────────────────────────────────────────────────────────
def deliver(host, text, problems, dry):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "last-summary.txt").write_text(text + "\n")
    if dry or host == "cumulus2":
        return "dry run: not held or sent" if dry else "kept in logs/boot-recovery (no Telegram path here)"
    lease = HERE / "logs" / "telewarden-lease"
    deadline = time.time() + LEASE_WAIT_S
    while time.time() < deadline and not (lease.exists() and time.time() - lease.stat().st_mtime < 600):
        time.sleep(20)
    creds = json.loads((HERE / "config/credentials.json").read_text())
    tok, chat = creds["telegram_bot_token"], creds["telegram_user_id"]
    sys.path.insert(0, str(HERE))
    from telegram_outbox import hold, record
    if hold(text, tok, job="boot_recovery"):
        return "held for Telewarden"
    if not problems:
        return "kept in the log: Telewarden lease not fresh, nothing needs Buddy"
    data = json.dumps({"chat_id": int(chat), "text": text[:4000]}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=30).read()
        record(text, True, tok)
        return "sent by Telegram: Telewarden lease not fresh"
    except Exception as e:                       # noqa: BLE001
        record(text, False, tok)
        return f"Telegram send did not go through ({type(e).__name__})"


# ── the run ───────────────────────────────────────────────────────────────────
def run(dry=False, since=None):
    if not DARWIN:      # systemctl --user from a system unit; buddy is uid 1001 on CUMULUS1, 1000 on CUMULUS2
        os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    host = host_name()
    cfg = HOSTS[host]
    boot = boot_time()
    start, source = (since, "given") if since else last_alive(boot)
    out, problems = [], []
    out.append(f"Boot recovery {host.upper()}: booted {hhmm(boot)}, last alive {hhmm(start)} "
               f"({source}), off for {round((boot - start) / 3600, 1)} h.")
    if source == HB_AFTER_BOOT:     # S697: never again a guessed 24 h outage and its re-runs
        problems.append("⚠ boot recovery ran after this boot was already handled (heartbeat newer than the boot); downtime not counted, nothing re-run")

    ready = wait_ready(cfg, time.time() + WAIT_S)
    out.append("Ready after boot: " + ", ".join(f"{k} {v} s" for k, v in ready.items() if v is not None) + ".")
    for k, v in ready.items():
        if v is None:
            problems.append(f"⚠ {k} unreachable after {WAIT_S} s")

    settle_by = max(time.time(), boot + SETTLE_S) if not since else time.time() + 60
    reran, caught, skipped, private = [], [], [], 0
    if DARWIN:
        jobs = launchd_jobs()
        for j in jobs:
            p = launchd_problem(j)
            if p and not PRIVATE.search(j["label"]):
                problems.append(f"⚠ {j['label']} is {p}")
        for j in jobs:
            cal = j.get("plist", {}).get("StartCalendarInterval")
            if not cal or not cal_hits(cal, start, boot, first_only=True):
                continue
            name = j["label"].replace("com.cirrus.", "")
            nxt = (cal_hits(cal, time.time(), time.time() + 8 * 86400, first_only=True) or [0])[0]
            if PRIVATE.search(j["label"]):
                private += 1
            elif j["runs"] not in ("", "0"):
                caught.append(name)
            elif j["label"] in cfg["owned"]:
                skipped.append(f"{name} (renewal recovery)")
            elif j["label"] in cfg["catchup"] and nxt - time.time() > SOON_H * 3600:
                if dry:
                    reran.append(f"{name} (would re-run)")
                    continue
                before = j["runs"]
                sh(["sudo", "-n", "/bin/launchctl", "kickstart", "system/" + j["label"]], 30)
                while time.time() < settle_by:
                    time.sleep(15)
                    st = launchd_state(j["label"])
                    if st["runs"] != before and st["state"] != "running":
                        break
                st = launchd_state(j["label"])
                if st["last exit code"] == "0":
                    reran.append(name)
                else:
                    problems.append(f"⚠ {name}: re-run after the outage ended with exit code {st['last exit code']}")
            else:
                skipped.append(f"{name} (next {hhmm(nxt)})" if nxt else name)
    else:
        for user in (False, True):
            units = enabled_units(cfg, user)
            for name, r in units.items():
                p = unit_problem(name, r)
                if p:
                    problems.append(f"⚠ {'user ' if user else ''}{name} is {p}")
        missed = systemd_missed(start, boot, False) + systemd_missed(start, boot, True)
        for job in missed:
            name = job["job"].replace(".service", "")
            if PRIVATE.search(name):
                private += 1
                continue
            if job["ran"]:
                while time.time() < settle_by and systemd_state(job).get("ActiveState") in ("activating", "active"):
                    time.sleep(15)
                st = systemd_state(job)
                if epoch(st.get("ExecMainStartTimestamp")) > boot + SETTLE_S + 600:
                    caught.append(name)          # its latest run is a later one: says nothing of the boot run
                elif st.get("ActiveState") in ("activating", "active"):
                    caught.append(f"{name} (still running)")
                elif st.get("Result") == "success":
                    caught.append(name)
                else:
                    problems.append(f"⚠ {name}: catch-up run at boot ended {st.get('Result')} "
                                    f"(exit {st.get('ExecMainStatus')})")
            elif job["job"] in cfg["catchup"] and job["next"] - time.time() > SOON_H * 3600:
                if dry:
                    reran.append(f"{name} (would re-run)")
                    continue
                systemd_start(job)
                time.sleep(5)
                while time.time() < settle_by and systemd_state(job).get("ActiveState") in ("activating", "active"):
                    time.sleep(15)
                st = systemd_state(job)
                if st.get("Result") == "success" and st.get("ActiveState") not in ("activating", "active"):
                    reran.append(name)
                else:
                    problems.append(f"⚠ {name}: re-run after the outage ended {st.get('ActiveState')}/"
                                    f"{st.get('Result')}")
            else:
                skipped.append(f"{name} (next {hhmm(job['next'])})" if job["next"] else name)
    if caught:
        out.append(f"Ran since boot ({len(caught)}): " + ", ".join(sorted(caught)) + ".")
    if reran:
        out.append(f"Re-run after the outage ({len(reran)}): " + ", ".join(sorted(reran)) + ".")
    if skipped:
        out.append(f"Skipped by the outage, left to their next run ({len(skipped)}): "
                   + ", ".join(sorted(skipped)) + ".")
    if private:
        out.append(f"{private} private job(s) skipped, not re-run.")
    if not (caught or reran or skipped or private):
        out.append("No scheduled run fell inside the downtime.")

    if host == "cumulus1":
        line = cumulus2_model(time.time() + (60 if since else 360))
        (problems if line.startswith("⚠") else out).append(line)
        # its own run may finish after ours: wait for it until Skywarden's 20-minute cap
        info, probs = cumulus2_summary(time.time() + 60 if since else max(time.time() + 120, boot + SETTLE_S),
                                       start)
        out += info
        problems += probs
    if cfg["intake"]:
        lines, probs = request_lines(cfg, start, boot)
        out += lines
        problems += probs
        tg = telegram_line(start, boot)
        if tg:
            out.append(tg)
    text = "\n".join(out + problems) if problems else "\n".join(out + ["Everything checked is up."])
    how = deliver(host, text, problems, dry)
    if host == "cumulus1" and not dry:
        try:
            SETTLED.write_text(f"{int(time.time())}\n")
        except OSError:
            pass                                 # no RuntimeDirectory (manual run): Skywarden's cap applies
    print(text)
    print(f"-> {how}")
    return 0                                     # problems travel in the summary, not as a failed unit


def first_run_this_boot():
    """Mark this boot as handled; False if it already was. Marked before the run, so a
    crash or a manual restart never repeats a summary (or re-opens a case set fixed)."""
    STATE.mkdir(parents=True, exist_ok=True)
    mark, bid = STATE / "booted", boot_id()
    try:
        old = mark.read_text().strip()
    except OSError:
        old = ""
    if old == bid or (old.isdigit() and abs(int(old) - boot_time()) < 120):   # or a pre-S697 mark
        if old != bid:
            mark.write_text(f"{bid}\n")
        return False
    mark.write_text(f"{bid}\n")
    return True


def auto():
    """CIRRUS: every 10 min. Heartbeat, or the boot run once per boot."""
    if not first_run_this_boot():
        (STATE / "heartbeat").touch()
        return 0
    try:
        return run()
    finally:
        (STATE / "heartbeat").touch()


def main(argv):
    if "--auto" in argv:
        return auto()
    since = None
    if "--since" in argv:
        since = datetime.strptime(argv[argv.index("--since") + 1], "%Y-%m-%d %H:%M").timestamp()
    dry = "--dry-run" in argv
    if not (dry or since) and not first_run_this_boot():
        print("boot recovery already ran this boot; use --dry-run [--since] to look again")
        return 0
    return run(dry=dry, since=since)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
