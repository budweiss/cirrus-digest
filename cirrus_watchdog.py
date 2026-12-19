#!/usr/bin/env python3
"""
cirrus_watchdog.py — CIRRUS-side service watchdog + self-heal (Session 35).

The CIRRUS twin of the MacBook's heartbeat.py: every 30 min
(com.cirrus.watchdog LaunchAgent) it checks the com.cirrus.* services,
repairs what it can, and — because it runs ON the box that owns the Telegram
credentials — alerts Buddy DIRECTLY even when the bot itself is the casualty
(tonight's failure mode: bot crash-looping on malformed credentials.json,
discovered only by a silent /help).

Checks per service:
  com.cirrus.bot     loaded + process alive; if dead: is credentials.json
                     valid JSON? (reports exact parse position, never contents)
  com.cirrus.api     GET http://127.0.0.1:5001/status with the local token
  com.cirrus.tunnel  loaded + cloudflared process present
  com.cirrus.daily / com.cirrus.devloop   loaded (scheduled jobs — no PID
                     expected between runs)

Repair: launchctl kickstart -k (persistent services only). 3 consecutive
failed repairs → stop retrying, alert HUMAN NEEDED with the diagnosis.
Never touches credentials; never reinstalls plists (launchctl state only).

Reporting: appends src="cirrus" to logs/heartbeats.json (same file the
MacBook reports into → /status shows both) and Telegrams Buddy on any
repair/degradation (deduped per episode via logs/watchdog-state.json).

Manual run:  cd ~/projects/cirrus-digest && python3 cirrus_watchdog.py
Self-test:   python3 cirrus_watchdog.py selftest   (offline, no services)
"""

import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

# S84 (T51): one definition of these, shared with cirrus_api and dev_agent.
from launchd_util import launchctl_target, kickstart_cmd

PROJECT_DIR = Path.home() / "projects/cirrus-digest"
CREDS_PATH  = PROJECT_DIR / "config/credentials.json"
STATE_PATH  = PROJECT_DIR / "logs/watchdog-state.json"
HB_PATH     = PROJECT_DIR / "logs/heartbeats.json"
LOG_PATH    = PROJECT_DIR / "logs/watchdog.log"

PERSISTENT = {"com.cirrus.bot", "com.cirrus.api", "com.cirrus.tunnel"}
SCHEDULED  = {"com.cirrus.daily", "com.cirrus.devloop",
              "com.cirrus.tailscaleheal"}   # S579: idempotent, safe to kickstart
# MONITOR_ONLY (S49): scheduled agents we watch for loaded + clean-exit and ALERT
# on trouble, but NEVER kickstart — several of these send client email, and a
# repair kickstart would fire an off-schedule send. Loaded/exit monitoring only;
# run-success is tracked separately by job_status.py / jobs_check.py.
# S57: billsnow / billnewdev / pedagogy were CUT OVER to CUMULUS and intentionally
# unloaded on CIRRUS — dropped from this set so the watchdog doesn't false-alarm
# "not loaded" for jobs that no longer live here. Their run-success is now watched
# from CUMULUS's ledger via the morning brief (job_status node-aware pull); their
# service health on CUMULUS is managed by systemd (see the CUMULUS-watchdog TODO).
# S560: jobscheck too. Its 16:30 alert was refused by Telegram for a week while
# it exited 0; it now exits 1 on a refused part, and this short alert gets through.
MONITOR_ONLY = {"com.cirrus.morningbrief", "com.cirrus.stratusreview",
                "com.cirrus.privacymon", "com.cirrus.macstudiowatch",
                "com.cirrus.jobscheck"}
MAX_REPAIRS = 3


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ── independent Telegram send (works when the bot is down) ────────────────────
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


def telegram(text: str, fix: bool = False) -> bool:
    try:
        creds = json.loads(CREDS_PATH.read_text())
        token, chat = creds["telegram_bot_token"], creds["telegram_user_id"]
    except Exception as e:
        log(f"telegram unavailable (creds: {e})")
        return False
    # S701, Buddy 11-11: no Telegram for a fix. A repair this watchdog made, and the
    # all-clear after an episode, go to Telewarden instead (fails open to a send).
    if fix and _hold(text, token, job="cirrus_watchdog"):
        return True
    try:
        data = json.dumps({"chat_id": int(chat), "text": text,
                           "parse_mode": "Markdown"}).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data,
            headers={"Content-Type": "application/json",
                     "User-Agent": "CirrusWatchdog/1.0"})
        urllib.request.urlopen(req, timeout=30).read()
        _outbox(text, True, token)
        return True
    except Exception as e:
        log(f"telegram send failed: {e}")
        _outbox(text, False, token)
        return False


# ── checks ────────────────────────────────────────────────────────────────────
def launchctl_state():
    """label -> (pid_or_None, exit_code) for every loaded com.cirrus.* job.

    S71: reads BOTH domains. `launchctl list` only reports the caller's own
    bootstrap namespace, so once jobs began converting to system LaunchDaemons a
    single call could no longer see all of them — and the watchdog would have
    reported healthy daemons as "not loaded in launchctl" and tried to repair
    things that were fine. A watchdog that is blind to half the machine is worse
    than none, because it manufactures confidence.
    """
    # THREE sources, because no single one sees the whole machine during the
    # LaunchAgent -> LaunchDaemon migration, and being blind in either direction
    # makes the watchdog cry wolf:
    #   * as a GUI agent, it could not see converted daemons  (seen live 11:19,
    #     reporting a healthy com.cirrus.api as "not loaded" and then failing to
    #     "repair" it);
    #   * as a system daemon, `launchctl list` returns the SYSTEM domain, so the
    #     not-yet-converted GUI agents vanish instead (seen live 11:24, same
    #     false alarm about com.cirrus.daily / devloop / morningbrief).
    # Reading all three costs nothing and is correct at every point of the
    # migration, including both ends of it.
    def _dump(*args):
        try:
            return subprocess.run(["launchctl", *args], capture_output=True,
                                  text=True, timeout=20).stdout
        except Exception:
            return ""

    out = _dump("list")
    sysout = _dump("print", "system")
    guiout = _dump("print", f"gui/{os.getuid()}")
    st = {}
    for line in (sysout + "\n" + guiout).splitlines():
        parts = line.split()
        # rows look like:  <pid|-> <status> com.cirrus.foo
        if len(parts) == 3 and parts[2].startswith("com.cirrus."):
            pid = None if parts[0] in ("-", "0") else parts[0]
            try:
                code = int(parts[1])
            except ValueError:
                code = 0
            st[parts[2]] = (pid, code)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2].startswith("com.cirrus."):
            pid = None if parts[0] == "-" else parts[0]
            try:
                code = int(parts[1])
            except ValueError:
                code = 0
            st[parts[2]] = (pid, code)
    return st


def creds_diagnosis() -> str:
    """'' if credentials.json parses; else the parse error (position only)."""
    try:
        json.loads(CREDS_PATH.read_text())
        return ""
    except Exception as e:
        return f"credentials.json INVALID: {e}"


def api_ok() -> bool:
    try:
        creds = json.loads(CREDS_PATH.read_text())
        tok = creds.get("api_token", "")
        req = urllib.request.Request(
            f"http://127.0.0.1:5001/status?token={tok}",
            headers={"User-Agent": "CirrusWatchdog/1.0"})
        body = urllib.request.urlopen(req, timeout=15).read().decode()
        return '"ok"' in body
    except Exception:
        return False


def cloudflared_running() -> bool:
    r = subprocess.run(["pgrep", "-x", "cloudflared"], capture_output=True)
    return r.returncode == 0




def kickstart(svc: str):
    # S84 (T51): a system-domain daemon needs root. Without it this returned
    # False for every converted LaunchDaemon, i.e. the self-healing restart
    # could not heal the jobs most worth healing.
    return subprocess.run(kickstart_cmd(launchctl_target(svc)),
                          capture_output=True, text=True).returncode == 0


# ── main pass ────────────────────────────────────────────────────────────────
# ── S83: log error-RATE watch ────────────────────────────────────────────────
# The gap this closes, precisely. On 2026-08-24 a second cirrus_bot started (an
# ignored `selftest` argument) and 409-Conflicted the launchd-owned one at ~60
# errors/min for four days. This watchdog saw com.cirrus.bot loaded with a live
# PID and called it healthy — and it was healthy. There were simply TWO of it,
# and the only evidence anywhere was ~290,000 "HTTP Error 409: Conflict" lines
# in a log that nothing read.
#
# So watch the RATE, not the presence. A box where every service is up and one
# log is screaming is a broken box, and until now nothing here could say so.
LOG_WATCH = {
    # log file      -> error lines per hour that count as a fault
    "bot.log":        30,   # steady state ~0; the 409 storm ran at ~3600/h
    "watchdog.log":   30,
    "digest.log":    120,   # legitimately logs per-source 403s and timeouts
                            # DURING a run and still completes — a threshold
                            # under that would cry wolf every Sunday, and a
                            # check that cries wolf gets switched off
}
LOG_ERR_RX     = re.compile(r"error|failed|conflict|traceback", re.I)
_LOG_TS_RX     = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
LOG_TAIL_BYTES = 512 * 1024


def log_error_rates(now=None, log_dir=None):
    """Findings for every watched log whose last-hour error rate is over its
    threshold. Reads only the TAIL — bot.log reached 290k lines, and a check
    that must read all of it is a check that gets turned off.

    A MISSING log is reported, never skipped as clean (T8): "could not look"
    and "looked and it was fine" are different answers.
    """
    now = now or datetime.now()
    d = Path(log_dir) if log_dir else (PROJECT_DIR / "logs")
    findings = []
    for name, limit in sorted(LOG_WATCH.items()):
        fp = d / name
        try:
            with open(fp, "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - LOG_TAIL_BYTES))
                text = f.read().decode("utf-8", "replace")
        except FileNotFoundError:
            findings.append(f"{name}: expected log is MISSING — cannot check it")
            continue
        except Exception as e:
            findings.append(f"{name}: unreadable ({e}) — cannot check it")
            continue
        n = 0
        for line in text.splitlines():
            m = _LOG_TS_RX.match(line)
            if not m:
                continue          # includes the partial first line of the tail
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if 0 <= (now - ts).total_seconds() <= 3600 and LOG_ERR_RX.search(line):
                n += 1
        if n > limit:
            findings.append(f"{name}: {n} error lines in the last hour "
                            f"(limit {limit}) — something is failing quietly")
    return findings


def fleet_controller_status():
    """Independent observation only; never fail over or restart another controller."""
    try:
        r = subprocess.run([
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "buddy@192.168.0.204",
            "/usr/bin/python3 /home/buddy/cirrus-digest/fleet_status.py"],
            capture_output=True, text=True, timeout=15)
        if r.returncode:
            return None
        data = json.loads(r.stdout)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def fleet_controller_health():
    data = fleet_controller_status()
    return bool(data) and data.get("ok") is True


FLEET_DEGRADED = "CUMULUS fleet controller unavailable/degraded; observation only, no failover"
# S787 (Telewarden tw-9b2362aba4): 581 "controller unavailable" lines since 11-03 were
# almost all one worker reporting its model not loaded: cumulus1's :8000 proxy lists
# gpt-oss:120b only while Ollama holds it, so a reboot, another model taking the memory
# (12-16: a scratch review loading medgemma-text at 64K) or a num_ctx reload reads as
# "down". When the controller gives a reason, name it; the controller itself is up.
FLEET_WORKER = "CUMULUS fleet worker degraded: %s; controller up, observation only, no failover"
FLEET_MODELS = {"cumulus1-gptoss": "gpt-oss:120b", "cumulus2-qwen": "qwen3.8-27b-fp8"}


def fleet_reason(data):
    parts = []
    for e in (data.get("errors") or [])[:2]:
        if not isinstance(e, dict):
            continue
        who = str(e.get("worker") or "controller")[:40]
        err, detail = str(e.get("error", ""))[:40], str(e.get("detail", ""))[:60]
        if err == "StopIteration" or detail.startswith("model_not_listed"):
            model = FLEET_MODELS.get(who) or detail.partition(":")[2] or "its model"
            parts.append("%s: %s not loaded (memory taken by another model, a reload or a restart)" % (who, model))
        else:
            parts.append("%s: %s%s" % (who, err or "error", " (%s)" % detail if detail else ""))
    return "; ".join(parts)
# S497 P1: fleet_autoreconcile (CUMULUS, every 10 min, after 10 min of silence) clears
# no-delivery stuck jobs. The human alert waits this long so it only fires when that
# did not happen (delivering project, busy worker, daily cap, refused step).
STUCK_GRACE_S = 40 * 60
QUAL_ALERT_S = 24 * 3600   # fleet_qualify.py gets the first 24 h of its 48 h window


def fleet_findings(data, now=None, seen=None):
    """S497 (Buddy, 2026-10-26): name what needs a human, with the exact fix.

    A stuck fleet job (unknown/orphaned) blocked learnwatch for days three times
    (S366, S406, S497) behind a vague "degraded" line, and the articles-infra
    qualification lapsed twice with no warning. Wording uses job ids and the
    expiry CLOCK time, never a countdown, so the per-episode Telegram dedupe in
    alert_if_needed() fires once per problem, not every 30-minute pass.
    "HUMAN NEEDED" makes the pass 'degraded' (⚠️), which is what these are.
    """
    import time as _time
    now = _time.time() if now is None else now
    if not data:
        return [FLEET_DEGRADED]
    out, waiting, current = [], False, set()
    for job in data.get("unsettled") or []:
        jid = str(job.get("id", "")) if isinstance(job, dict) else ""
        if not re.fullmatch(r"[0-9a-f]{32}", jid):
            continue
        current.add(jid)
        if seen is not None and now - seen.setdefault(jid, now) < STUCK_GRACE_S:
            waiting = True        # the auto-clearer's turn first
            continue
        state = job.get("state", "?")
        fix = ("runner fleet-reconcile args.id=" + jid if state in ("unknown", "suspected_stall", "cancelling")
               else "runner fleet-abandon args.id=" + jid if state == "queued"
               else "inspect with runner fleet-inspect")
        out.append("CUMULUS fleet job %s is STUCK (%s), blocking its lane — HUMAN NEEDED: %s"
                   % (jid[:8], state, fix))
    for q in data.get("qualifications") or []:
        exp = q.get("expires") if isinstance(q, dict) else None
        if not isinstance(exp, (int, float)) or exp - now > QUAL_ALERT_S:
            continue
        # S497 P2: fleet_qualify.py renews automatically on evidence from 48 h out,
        # twice a day. Reaching 24 h means it has not managed to -- usually because
        # the evidence gate failed; its ledger row says why.
        out.append("%s research qualification %s %s and automatic renewal has not succeeded — HUMAN NEEDED: "
                   "see the fleetqualify ledger note; manual override: runner fleet-qualify-renew"
                   % (q.get("project", "?"), "EXPIRED" if exp <= now else "expires",
                      datetime.fromtimestamp(exp).strftime("%a %m-%d %H:%M")))
    if seen is not None:
        for jid in [k for k in seen if k not in current]:
            del seen[jid]
    if data.get("ok") is not True and not out and not waiting:
        why = fleet_reason(data)
        out.append(FLEET_WORKER % why if why else FLEET_DEGRADED)
    return out


def check_and_heal():
    """Returns (status, notes:list). status: ok | repaired | degraded."""
    try:
        state = json.loads(STATE_PATH.read_text())
    except Exception:
        state = {}
    st = launchctl_state()
    findings, repairs = [], []
    if (PROJECT_DIR / "config/fleet-observer.enabled").exists():
        findings.extend(fleet_findings(fleet_controller_status(),
                                       seen=state.setdefault("_fleet_stuck_seen", {})))
    try:
        from runtime_config import check_all
        check_all(Path(__file__).resolve().parent / "config")
    except Exception:
        findings.append("INVALID runtime configuration: check host overlay and sources")

    def svc_problem(svc):
        if svc not in st:
            return "not loaded in launchctl"
        pid, code = st[svc]
        if svc in PERSISTENT and pid is None:
            # bot special-case: the usual killer is a broken creds file —
            # kickstarting into a crash-loop helps nobody; diagnose instead.
            if svc == "com.cirrus.bot":
                d = creds_diagnosis()
                if d:
                    return f"process dead + {d}"
            return f"process not running (last exit {code})"
        # Only treat a non-zero LAST exit code as a problem when the process
        # is NOT currently running. launchctl reports the previous exit
        # status even while a healthy replacement runs — and kickstart -k
        # itself leaves -15 (SIGTERM) behind, so checking it on a live pid
        # created a self-perpetuating 30-min kill loop (bot+api restarted
        # every pass, 2026-07-15/16 — Session 39 fix).
        if pid is None and code not in (0,):
            return f"last exit code {code}"
        return ""

    from intake_maintenance import held
    paused = held(Path(__file__).resolve().parent, 'paused_units')
    for svc in sorted(PERSISTENT | SCHEDULED | MONITOR_ONLY):
        if svc in paused and svc not in PERSISTENT:
            continue  # Explicit, time-bounded scheduled pause; no false repairs.
        problem = svc_problem(svc)
        # deeper functional checks even when launchctl looks fine
        if not problem and svc == "com.cirrus.api" and not api_ok():
            problem = "launchctl OK but /status not answering on :5001"
        if not problem and svc == "com.cirrus.tunnel" and not cloudflared_running():
            problem = "launchctl OK but no cloudflared process"
        if not problem:
            state[svc] = {"fails": 0}
            continue

        fails = state.get(svc, {}).get("fails", 0)
        findings.append(f"{svc}: {problem}")
        if "credentials.json INVALID" in problem:
            # unrepairable by us — human must fix the file (vi). Don't loop.
            state[svc] = {"fails": fails + 1}
            continue
        if svc in MONITOR_ONLY:
            # Alert only — NEVER kickstart (a repair would fire an off-schedule
            # client send). Buddy checks the job log / job_status for the cause.
            findings.append(f"{svc}: monitor-only, not auto-repaired — check the job log")
            state[svc] = {"fails": fails + 1}
            continue
        if fails >= MAX_REPAIRS:
            findings.append(f"{svc}: {fails} repairs failed — HUMAN NEEDED")
            continue
        if svc in PERSISTENT or svc in SCHEDULED:
            ok = kickstart(svc)
            # verify: re-list; persistent services should have a PID shortly
            import time as _t
            _t.sleep(3)
            st2 = launchctl_state()
            healthy = svc in st2 and (svc in SCHEDULED or st2[svc][0] is not None)
            repairs.append(f"{svc}: kickstart {'OK' if ok and healthy else 'did not stick'}")
            state[svc] = {"fails": 0 if (ok and healthy) else fails + 1,
                          "last_repair": datetime.now().isoformat()}

    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")

    if not findings:
        return "ok", []
    bad = any("HUMAN NEEDED" in f or "INVALID" in f or "monitor-only" in f
              for f in findings) or \
          any("did not stick" in r for r in repairs)
    return ("degraded" if bad else "repaired"), findings + repairs


def record_heartbeat(status, notes):
    try:
        hb = json.loads(HB_PATH.read_text()) if HB_PATH.exists() else {}
    except Exception:
        hb = {}
    now = datetime.now().isoformat(timespec="seconds")
    entry = hb.get("cirrus", {})
    history = entry.get("history", [])
    note = "; ".join(notes)[:400] if notes else "all services healthy"
    history.append({"ts": now, "status": status, "note": note[:120]})
    hb["cirrus"] = {"ts": now, "status": status, "note": note,
                    "history": history[-20:]}
    HB_PATH.parent.mkdir(parents=True, exist_ok=True)
    HB_PATH.write_text(json.dumps(hb, indent=2) + "\n")


def alert_if_needed(status, notes):
    """Telegram on non-ok, deduped: only when the note-set changes."""
    if status == "ok":
        return
    try:
        state = json.loads(STATE_PATH.read_text())
    except Exception:
        state = {}
    sig = "|".join(sorted(notes))[:300]
    if state.get("_last_alert_sig") == sig:
        return   # same problem already reported this episode
    state["_last_alert_sig"] = sig
    STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")
    icon = "🔧" if status == "repaired" else "⚠️"
    telegram(f"{icon} *CIRRUS watchdog* ({status}):\n" +
             "\n".join(f"• {n}" for n in notes[:8]), fix=status == "repaired")


def clear_alert_episode(status):
    if status != "ok":
        return
    try:
        state = json.loads(STATE_PATH.read_text())
    except Exception:
        return
    if state.pop("_last_alert_sig", None) is not None:
        STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")
        telegram("✅ *CIRRUS watchdog*: all services healthy again.", fix=True)


def main():
    log("watchdog pass start")
    status, notes = check_and_heal()
    # S83: every service can be UP while something screams into a log nobody
    # reads. Fold that in here so it travels the same heartbeat/alert path,
    # including the existing per-episode dedupe.
    lognotes = log_error_rates()
    if lognotes:
        status = "degraded"
        notes = list(notes) + lognotes
    record_heartbeat(status, notes)
    alert_if_needed(status, notes)
    clear_alert_episode(status)
    log(f"watchdog pass done: {status}" + (f" — {'; '.join(notes)[:200]}" if notes else ""))


# ── offline self-test ─────────────────────────────────────────────────────────
def _selftest():
    ok = fail = 0

    def check(name, cond):
        nonlocal ok, fail
        ok, fail = (ok + 1, fail) if cond else (ok, fail + 1)
        print(f"  [{'OK ' if cond else 'FAIL'}] {name}")

    # S57: the cut-over jobs must NOT be watched on CIRRUS (they moved to CUMULUS).
    moved = {"com.cirrus.billsnow", "com.cirrus.billnewdev", "com.cirrus.pedagogy"}
    check("moved jobs dropped from MONITOR_ONLY", not (MONITOR_ONLY & moved))

    import tempfile
    global PROJECT_DIR, CREDS_PATH, STATE_PATH, HB_PATH, LOG_PATH
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        PROJECT_DIR, CREDS_PATH = tdp, tdp / "credentials.json"
        STATE_PATH, HB_PATH, LOG_PATH = (tdp / "state.json", tdp / "hb.json",
                                         tdp / "wd.log")
        # creds diagnosis: invalid file reports position, not contents
        CREDS_PATH.write_text('{"a": 1,\n "b": }')
        d = creds_diagnosis()
        check("creds_diagnosis flags invalid JSON", "INVALID" in d)
        check("creds_diagnosis leaks no values", "1" not in d.split("line")[0].replace("credentials.json", ""))
        CREDS_PATH.write_text('{"a": 1}')
        check("creds_diagnosis passes valid JSON", creds_diagnosis() == "")

        # heartbeat record round-trip
        record_heartbeat("repaired", ["com.cirrus.bot: kickstart OK"])
        hb = json.loads(HB_PATH.read_text())
        check("heartbeat row written (src=cirrus)", hb["cirrus"]["status"] == "repaired")
        record_heartbeat("ok", [])
        hb = json.loads(HB_PATH.read_text())
        check("heartbeat history accumulates", len(hb["cirrus"]["history"]) == 2)

        # S701: a repair and the all-clear are offered to Telewarden; a degraded alert is not
        global _hold
        real_hold, real_open = _hold, urllib.request.urlopen
        offered, posted = [], []
        _hold = lambda text, token, job=None: offered.append((job, text[:30])) or True
        urllib.request.urlopen = lambda *a, **k: posted.append(1) or (_ for _ in ()).throw(OSError("no network in selftest"))
        try:
            fake = dict.fromkeys(("telegram_bot_token", "telegram_user_id"), "1")   # no real value
            CREDS_PATH.write_text(json.dumps(fake))
            STATE_PATH.write_text("{}")
            alert_if_needed("repaired", ["com.cirrus.bot: kickstart OK"])
            clear_alert_episode("ok")
            n_fix = len(offered)
            alert_if_needed("degraded", ["com.cirrus.x: monitor-only, not auto-repaired"])
            check("S701: repair and all-clear held for Telewarden, degraded still sent",
                  n_fix == 2 and all(j == "cirrus_watchdog" for j, _ in offered)
                  and len(offered) == 2 and posted == [1])
        finally:
            _hold, urllib.request.urlopen = real_hold, real_open

        # ---- S83: log error-rate watch ----
        ld = tdp / "logs"; ld.mkdir()
        t = datetime.now()

        def _write(name, count, minutes_ago, text="HTTP Error 409: Conflict"):
            stamp = t - __import__("datetime").timedelta(minutes=minutes_ago)
            (ld / name).write_text("".join(
                "[%s] API error (getUpdates): %s\n"
                % (stamp.strftime("%Y-%m-%d %H:%M:%S"), text)
                for _ in range(count)))

        _write("bot.log", 200, 10)                 # 200 errors, 10 min ago
        (ld / "watchdog.log").write_text("")
        (ld / "digest.log").write_text("")
        f = log_error_rates(now=t, log_dir=ld)
        check("log watch: a screaming log is reported",
              any("bot.log" in x and "200 error lines" in x for x in f))

        # the whole point of a RATE: yesterday's storm is not today's fault
        _write("bot.log", 200, 60 * 26)
        f = log_error_rates(now=t, log_dir=ld)
        check("log watch: errors OLDER than the window do not fire",
              not any("bot.log" in x for x in f))

        # thresholds are per-log: 50 is a fault for the bot, normal for a digest
        _write("bot.log", 50, 5)
        _write("digest.log", 50, 5, text="Fetch error: 403 Forbidden")
        f = log_error_rates(now=t, log_dir=ld)
        check("log watch: per-log threshold — 50 trips bot.log",
              any("bot.log" in x for x in f))
        check("log watch: per-log threshold — 50 does NOT trip digest.log",
              not any("digest.log" in x for x in f))

        # T8: a log we could not read must not read as clean
        (ld / "bot.log").unlink()
        f = log_error_rates(now=t, log_dir=ld)
        check("log watch: a MISSING log is reported, not silently clean",
              any("bot.log" in x and "MISSING" in x for x in f))

        # and a genuinely quiet box stays quiet
        for n in ("bot.log", "watchdog.log", "digest.log"):
            (ld / n).write_text("[%s] all good\n" % t.strftime("%Y-%m-%d %H:%M:%S"))
        check("log watch: a quiet box produces NO findings",
              log_error_rates(now=t, log_dir=ld) == [])

        # alert dedupe signature
        STATE_PATH.write_text("{}")
        state = json.loads(STATE_PATH.read_text())
        state["_last_alert_sig"] = "x|y"
        STATE_PATH.write_text(json.dumps(state))
        check("dedupe state persists", "_last_alert_sig" in json.loads(STATE_PATH.read_text()))

    print(f"\n{ok} passed, {fail} failed")
    return fail == 0


if __name__ == "__main__":
    if sys.argv[1:] in (["selftest"], ["--selftest"]):
        sys.exit(0 if _selftest() else 1)
    if sys.argv[1:]:raise SystemExit("usage: cirrus_watchdog.py [selftest|--selftest]")
    main()
