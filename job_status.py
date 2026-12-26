"""
job_status.py  (S49, 2026-08-01)
===============================================================================
Tiny run-status ledger for CIRRUS scheduled jobs. Each scheduled job calls
record(name, ok, note) when it finishes; the morning brief and jobs_check.py
read summarize() to report which jobs ran and succeeded.

This is the "did it actually run & succeed" half of monitoring. The 30-minute
cirrus_watchdog covers the other half ("is the agent loaded / did it exit
non-zero"). Together they catch both failure modes.

Stdlib only. Never raises to the caller — a monitoring write must not break the
job it is monitoring.
"""
import json
import re
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

STATUS_PATH = Path.home() / "projects/cirrus-digest/logs/jobs-status.json"

# Expected cadence, in hours, with a grace window baked in. A job whose last
# successful run is older than this is "overdue".
CADENCE_H = {
    "serverrequestwatch": 0.25,  # S716: server-local five-minute callback monitor
    # S99. Both added the same session they were created, because
    # placement-audit refused them otherwise -- "a job nobody watches fails
    # silently" -- and it was right: neither would have been noticed if it
    # stopped.
    "accesscheck":    2,        # every 30 min on cumulus1 (S101) — watches all
                                # three boxes at BOTH layers and is the only thing
                                # that watches cumulus2 at all
    "ytwatch":       26,        # daily 05:30 (YT-WATCH claim extractor)
    # S412: daily 07:10 CIRRUS — Aggie's client-facing YouTube brief (OFFER).
    # Depends on ytwatch's findings, which run 05:30 with a 90-min deadline;
    # 26h grace absorbs a transient extraction that slips a day (the digest
    # waits for findings rather than sending nothing).
    "aggieyt":       26,
    "aggiecollect":  26,        # dedicated latest-video collection, daily 00:30
    "environmentscan": 26,     # daily official-source review at 06:45
    "stockam": 96,  # preserved app review cadence migrated to CIRRUS/CUMULUS
    "stockpm": 96,  # preserved app review cadence migrated to CIRRUS/CUMULUS
    "stockscorecard": 192,  # preserved app review cadence migrated to CIRRUS/CUMULUS
    "stockdiscovery": 192,  # preserved app review cadence migrated to CIRRUS/CUMULUS
    "shoredigest": 120,  # preserved app review cadence migrated to CIRRUS/CUMULUS
    "personalopinion": 96,  # preserved app review cadence migrated to CIRRUS/CUMULUS
    "opinionaireview": 24 * 8,  # weekly Sunday 10:30; CIRRUS dispatches to CUMULUS
    "yahooreview":   24 * 8,    # Thursday 09:00; private header-only review on CUMULUS
    "yahooapply":    26,        # 09:05; only due, explicitly submitted choices
    "learnwatch":    26,        # daily 01:15 (S308 Medium/Substack server-learnings read)
    "macstudiowatch": 26,       # S406: daily 16:45 CIRRUS, official Apple + Telegram
    "telegrammorning": 26,     # S825: daily 09:00 CIRRUS Telegram review (runner/telegram_morning.py)
    "foundationrenewal":        26,  # daily 04:50 CIRRUS (S316 approval-renewal due check)
    "foundationrenewalcumulus": 26,  # daily 04:40 CUMULUS (S316; cloud + GPT-OSS + HOA)
    "foundationrenewalrecovery": 1,  # light 15-minute startup catch-up/grace monitor
    "foundationrenewalauto": 26,  # daily 10:00 CIRRUS, unattended local review/install
    # S141 -> S253. Project Immaculate guards deadlines that cannot be
    # re-opened. Since S253 one twice-daily tick (immaculate-tick.timer, 09:00
    # and 21:00 on cumulus1) watches for each week's contest and, after each
    # game, runs the resolve pass and sends the recap -- so its row is the one
    # Immaculate heartbeat, and a failed step inside it sets ok=False here.
    # 12h between runs + 2h grace. Retired S253 as separate rows because they
    # no longer run on a fixed beat: immaculatecheck (the daily check),
    # immaculatewednesdayreport (the recap, now sent after each game) and
    # immaculatewednesdayresolve.
    "immaculatetick": 14,
    # S169. The deterministic Saturday final-recap email (systemd timer on
    # CUMULUS, Sat 09:05) — after the session-task version fired at 09:00 on
    # 2026-09-12, ran the check, and never reached the send, silently. Weekly
    # beat, records "no active contest" off-season; 192h = a week + grace.
    "immaculatesaturdayfinal": 192,
    # S148. Daily 01:00 on CIRRUS. Watched from the day it was created, for the
    # reason at the top of this table -- and with extra force here, because this
    # job's ENTIRE purpose is noticing silence. One that stopped silently would
    # be the joke version of itself.
    "clientcontact":  26,
    "cumulusstatepull": 26,     # daily 01:45 (CIRRUS pulls cumulus1 non-git
                                # state so the backup chain does not start on
                                # Buddy's laptop; must beat Time Machine ~02:30)
    # S102 (S100 finding). intake was NOT in this table at all, which is the
    # whole reason it lost one pass at every boot for at least three boots with
    # nothing noticing. It cycles every ~15 min on both boxes (separate
    # mailboxes), so 2h is eight cycles of grace -- tight enough to see a stall,
    # loose enough not to cry wolf on a single slow cycle.
    "intake":         2,
    "morningbrief":  26,        # daily 07:30
    "modelhealth":   26,        # daily 05:30 (API-model check + self-heal, S56)
    "cloudflaredupdate": 26,    # S517: daily connector updater on each box
    "autoupdate": 26,           # CIRRUS dry run, 00:45
    "autoupdatecumulus": 26,    # S520: cumulus1 dry run, 01:30; distinct ledger name
    "pedagogy":      26,        # daily 06:00 (runs on CUMULUS since S57)
    "billnewdev":    24 * 8,    # weekly Monday + grace
    "billsnow":      24 * 8,    # weekly Monday + grace
    "billsam":       24 * 8,    # S554: weekly Monday + grace
    "billsampreflight": 24 * 8, # S585: Sunday 18:15 check of Monday's SAM.gov run
    # S537: SNOW guard (Sun 18:00 / Mon 11:00) and Bill watch (Mon 12:00 card,
    # daily 12:00 approvals) on CUMULUS; registered with the timers (T44).
    "snowpreflight":  24 * 8,
    "snowcatchup":    24 * 8,
    "billreportcard": 24 * 8,
    "approvalwatch":  26,
    "hoacountyrefresh": 24 * 33,  # S537: monthly, 2nd at 02:15
    # S81 CORRECTION: this said `24 * 8` -- weekly + grace -- since S57, when
    # the job WAS weekly. The timer on CUMULUS is `*-*-* 03:00:00` and the unit
    # calls itself "cirrus-hoaleads daily research": it has been DAILY for
    # months. At a 192h tolerance Bill's lead research could have stopped for a
    # full week and this check would have printed a tick every day of it. A
    # cadence looser than the schedule is not a safety margin, it is a blind
    # spot with a checkmark on it.
    "hoaleads":      26,        # daily 03:00 (DE HOA lead monitor, S57; CUMULUS)
    "stratusreview": 24 * 33,   # monthly + grace
    # S67: dropped to BI-WEEKLY (even ISO weeks). The sweep is ~416 Brave
    # queries in one burst -- the single largest line item in the Brave bill,
    # and at weekly cadence it exhausted the $25+$5 monthly cap around the
    # 22nd-25th, degrading search for every other consumer. The gate lives in
    # privacy_monitor.py; this cadence must track it or a normal skipped week
    # reads as "overdue" and trains us to ignore the overdue signal.
    "privacymon":    24 * 15,   # bi-weekly Sunday + grace
    # S67 vendor/account mail watcher (daily 07:20). Nothing watched the
    # operational inboxes for funds/quota/key-expiry/suspension mail before
    # this -- the Brave alert was found by eye.
    "vendormail":    26,        # daily 07:20
    # S66 business-idea pipeline (CIRRUS, daily 07:45 / 07:55 / 08:15).
    # Tracked separately rather than as one entry: during the shakedown week
    # it matters WHICH stage broke -- the report still sends (just thinner)
    # when the scan or ideation fails, so a single combined check would look
    # green while half the pipeline was dead.
    "businessideascan":   26,   # daily 07:45 -- RSS + email + search intake
    "businessideaideate": 26,   # daily 07:55 -- council generation
    "businessideareport": 26,   # daily 08:15 -- the email Buddy actually reads
    "businessideafeeds":  26,   # daily 07:40 -- judge trials (+ discover on Sundays)
    # S75: the two HEAVIEST jobs were absent from this table and never called
    # record(), so jobscheck-report and the morning brief said nothing about
    # them at all -- and a report that omits a job reads exactly like a report
    # where that job is fine (S74 found this; the S74 stall detector exists
    # because "could not check" must never render as "healthy").
    "daily":         26,        # daily 02:00
    "digest":        24 * 8,    # weekly Sunday 02:30 + grace
    # S81: the scout has recorded here since S77 and NOTHING read it, because
    # a ledger entry is only checked if it also appears in this table. On
    # 2026-08-27 it died at 02:00 on a transient DNS outage, wrote
    # ok=False/"FAILED: every provider failed" exactly as designed, and sat
    # unreported for six hours -- the write end was right and the read end had
    # never been told. Daily 02:00 on CUMULUS.
    "opportunityscout": 26,
    # S81: the rest of what placement.py's coverage check found unwatched.
    # Every one of these was a live scheduled job that no monitor looked at,
    # so the only way to learn it had stopped was to notice its output missing.
    "devloop":          26,     # daily 21:30 CIRRUS -- the self-repair loop
                                # itself, which watched everything but itself
    "devreport":        26,     # daily 06:30 CIRRUS -- the morning report; if
                                # THIS stops, the silence looks like a quiet
                                # night, which is the worst possible failure
                                # mode for a reporting job
    "halftimecatalogue": 26,    # daily 06:30 CUMULUS (Justin)
    "newsletterfetch":  18,     # S528, 06:15 + 14:15 CUMULUS; longest gap 16h
    "cumulusdailybrief": 26,    # daily 20:00 CUMULUS
    "halftimerouting":  24 * 8,  # weekly Sun 22:00 CUMULUS (Justin)
    "entitykbdigest":   24 * 8,  # weekly Mon 05:00 CUMULUS -- Bill, CLIENT-FACING
    # S81 THE FRONT DOOR. Daily 21:15 CIRRUS, fifteen minutes ahead of the
    # builder. Watched from the day it was installed rather than months later,
    # which is the entire point of T44 -- and placement.py's coverage check
    # would have failed the session wrap if this line were missing.
    "devfindings":      26,
    # S82 ALOPECIA P1. Daily 05:45 CUMULUS. Registered in the same change that
    # installed the timer -- T44's rule: a job is watched from the day it
    # exists, not from the day someone notices it stopped.
    "alopeciacollect":  26,
    # S87 THE FITNESS FUNCTION. Daily 00:00 CIRRUS. devloop_yield.py was written
    # in S73 and scheduled NOWHERE for eight days -- no plist, no timer, no
    # runner command, no caller -- while stall-check correctly reported the
    # ledger going stale and nothing acted on it. Armed and watched in the same
    # change (T44), and devloop_yield.main() now calls job_status.record: a
    # MAX_AGE row for a job that never records is a permanent false OVERDUE,
    # which is the REMOTE_JOBS trap described a few lines below.
    "devloopyield":     26,
    # S95 ALOPECIA P2. Weekly Fri 07:00 CUMULUS. 24*8 so a single missed Friday
    # shows before the next one is due. Registered in the same change that armed
    # the timer (T44) -- and this project is exactly why that rule exists: the
    # brief was DATE-CONFIRMED for 2026-09-01, nothing sent, and nothing noticed
    # until Buddy asked. main() calls job_status.record on both the sent and the
    # send_guard-blocked path, so this row can never become a permanent false
    # OVERDUE for a job that simply never records.
    "alopeciabrief":    24 * 8,
    # S177 ALOPECIA P5. Daily 05:50 CUMULUS. Registered in the same change
    # that armed the timer (T44) -- agent.py's main() calls job_status.record
    # on BOTH the normal reasoning-pass path and the budget-skip path (same
    # discipline alopeciabrief's own comment above describes), so a month
    # where the cap is hit every day still can't become a permanent false
    # OVERDUE for a job that simply never records.
    "alopeciaagent":    26,
    # S685 ALOPECIA weekly research synthesis. Sat 07:00 CUMULUS. 24*8, the
    # alopeciabrief reasoning: one missed Saturday shows before the next is due.
    # Registered in the same change that armed the timer (T44); main() records
    # on both the sent and the send_guard-held path.
    "alopeciasynthesis": 24 * 8,
    # S497: CUMULUS user timer every 10 min (fleet-autoreconcile.timer); watched from
    # day one so a clearer that stops running, or a stale controller, is visible.
    "fleetautoreconcile": 1,
    # S497 P2: fleet_qualify.timer 10:30 + 22:30 on CUMULUS (renews on evidence).
    "fleetqualify": 13,
    # S579: Tailscale self-heal, every 5 min. CIRRUS LaunchDaemon; cumulus1
    # system timer, whose row also carries cumulus2's state (it has no ledger).
    "tailscaleheal":        1,
    "tailscalehealcumulus": 1,
    # S613: Telewarden step two, every 5 min (CIRRUS LaunchDaemon). Its row is
    # ok=False only when a source has been unreadable for over an hour.
    "telewarden":           1,
    "telewardenfix":        22,  # S614: CIRRUS 13:15/17:00, independent of desktop
    # S629: Brave Postpaid -> Prepaid switch (brave_plan.py), every 30 min on CIRRUS.
    "braveplan":            2,
    # S809: hourly cloud spending notices, 14-day trial to 2027-01-05 (spend_watch.py).
    "spendwatch":           2,   # CIRRUS LaunchDaemon
    "spendwatchcumulus":    2,   # cumulus1 system timer
    # S737: two jobs placement found unwatched. Rime (cumulus1 timer :05/:35) also
    # watches the archive, report and Wisp jobs, so it must not stop unseen.
    "rimehealth":           2,   # written by a systemd ExecStartPost on cumulus1
    "codedrift":            2,   # S767: hourly cowork-code-drift.timer on cumulus1
    "aurora":              26,   # CIRRUS user LaunchAgent 06:20 (tools/aurora/daily.py)
}

# S57 cutover: these client jobs now RUN ON CUMULUS. When summarize() runs on
# CIRRUS (dev), it reads their status from CUMULUS's ledger over the read-only SSH
# link instead of the (now-stale) local ledger — so a moved job is reported from
# where it actually runs, not falsely flagged OVERDUE here.
REMOTE_JOBS   = {"billsnow", "billnewdev", "billsam", "billsampreflight", "pedagogy", "hoaleads",
                 "snowpreflight", "snowcatchup", "billreportcard", "approvalwatch", "hoacountyrefresh",
                 # S81 -- all of these run on CUMULUS, so when summarize()
                 # runs on CIRRUS their status must be read from CUMULUS's
                 # ledger. Omitting one here does not merely mis-attribute it:
                 # CIRRUS's own ledger has no entry, so it reports OVERDUE
                 # forever and trains us to ignore the overdue signal.
                 "opportunityscout", "halftimecatalogue", "halftimerouting",
                 "cumulusdailybrief", "entitykbdigest",
                 "alopeciacollect",                       # S82, runs on CUMULUS
                 "alopeciabrief",                         # S95, runs on CUMULUS
                 "alopeciaagent",                         # S177, runs on CUMULUS
                 "alopeciasynthesis",                     # S685, runs on CUMULUS
                 "fleetautoreconcile",                    # S497, CUMULUS user timer
                 "fleetqualify",                          # S497, CUMULUS user timer
                 "newsletterfetch",                       # S528, runs on CUMULUS
                 "foundationrenewalcumulus",              # S316, runs on CUMULUS
                 "immaculatetick",                         # S253, runs on CUMULUS
                 # S254: runs on CUMULUS since S169 but was never listed here,
                 # so CIRRUS reported it "DECLARED BUT NEVER RAN" and every
                 # summary all_ok=False -- while CUMULUS's own row said ok.
                 "immaculatesaturdayfinal",
                 # S102: accesscheck was added in S101 and NOT listed here, so
                 # CIRRUS looked for it locally, never found it, and printed
                 # "no run recorded yet" every time -- neutrally, so it never
                 # failed anything. That state is INDISTINGUISHABLE from the
                 # monitor being dead, and this is the only monitor that watches
                 # cumulus2 at all. Exactly the omission the comment above warns
                 # about, made four rows below the warning.
                 "autoupdatecumulus",                     # S520: read cumulus1 ledger
                 "tailscalehealcumulus",                  # S579, cumulus1 system timer
                 "accesscheck",                           # S101, runs on cumulus1
                 "rimehealth",                            # S737, cumulus1 system timer
                 "spendwatchcumulus",                     # S809, cumulus1 system timer
                 "codedrift"}                             # S767, cumulus1 system timer
REMOTE_HOST   = "buddy@192.168.0.204"                     # cumulus1 over LAN (CIRRUS read-only key)
REMOTE_STATUS = "cirrus-digest/logs/jobs-status.json"     # ~ on cumulus1


# ── S141: record() used to destroy this file ─────────────────────────────────
# Every job on a box writes its row into ONE shared file, and record() was a
# plain read-modify-write:
#
#     try:    data = json.loads(STATUS_PATH.read_text())
#     except: data = {}                    # <-- a failed read became "empty"
#     data[name] = {...}
#     STATUS_PATH.write_text(...)          # <-- then wrote THAT
#
# `write_text` truncates before it writes. Any job reading inside that window
# got an empty file, `except` turned that into `{}`, and the next write
# contained ONE row -- silently deleting every other job's status. Measured:
# one simulated torn read took a 3-job file down to 1.
#
# What it cost: jobs whose rows had been wiped looked to Skywarden's
# completeness check like jobs that had not run. `accesscheck` was reported
# missing for 28 hours while its journal shows 120 start/finish lines in that
# window -- it never missed a run. Skywarden then spent $0.45 per heartbeat
# reasoning about the phantom: $11.64 of September's $16.38, 71% of its budget,
# on stalls that never happened. The JSONDecodeError it logged at 05:27 today
# is a reader catching the same truncation window from the outside.
#
# Two independent fixes, because either alone leaves a hole:
#   * WRITE atomically (tmp file + os.replace). A reader now sees the old
#     complete file or the new complete file, never a half-written one. This
#     removes the window that creates the torn read in the first place.
#   * NEVER let a failed read mean "empty". A file that exists and does not
#     parse is CORRUPTION, and overwriting it takes every other job's history
#     with it. Retry first (an atomic writer's window is microseconds, so a
#     retry lands on a complete file), and if it still will not parse, keep a
#     copy before starting fresh.
#
# And take a lock across the read-modify-write, or two jobs whose timers
# coincide still lose one another's update -- a quieter version of the same
# bug, and the reason a row can go stale while the job runs fine.
_LOCK_SUFFIX = ".lock"
# S150. When a declared job was FIRST SEEN with no run on record. Separate from
# jobs-status.json on purpose: that file is written by the jobs themselves, and
# a watcher stamping rows into it would be indistinguishable from a job claiming
# to have run.
DECLARED_PATH = STATUS_PATH.parent / "jobs-declared.json"


def _read_status():
    """(data, problem). data is None when the file exists but cannot be trusted.

    The distinction is the whole point: "no file yet" is legitimately {}, while
    "a file that will not parse" must never be silently treated as {}.
    """
    try:
        if not STATUS_PATH.exists():
            return {}, ""
        raw = STATUS_PATH.read_text()
    except Exception as e:  # noqa: BLE001
        return None, f"unreadable ({type(e).__name__})"
    if not raw.strip():
        return None, "empty — a truncated write, not an empty ledger"
    try:
        data = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        return None, f"unparseable ({type(e).__name__})"
    return (data, "") if isinstance(data, dict) else (None, "not a JSON object")


def _write_status_atomic(data):
    """Replace the file in one step. Never raises. -> True on success."""
    try:
        STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATUS_PATH.with_name(f"{STATUS_PATH.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, STATUS_PATH)      # atomic on POSIX (both boxes)
        return True
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        return False


_PHRASE_RX = re.compile(r"[a-z][a-z0-9 _.:-]{2,59}")


def failure_note(exc):
    """'failed: <Type>', plus the message when it is a short lowercase phrase.

    S536: Halftime's ledger said only "failed: RuntimeError" while the job had
    raised "no cloud provider" or "vllm down". Developer phrases of that shape
    are kept; anything else (capitals, quotes, slashes, URLs, long text) is
    dropped, so a payload or private line never reaches the ledger. For
    non-private jobs; private jobs keep their own stricter label rules. It
    lives here, not in each job, because those job files are contract-pinned.
    """
    text = str(exc)
    return "failed: " + type(exc).__name__ + (": " + text if _PHRASE_RX.fullmatch(text) else "")


def record(name, ok, note=""):
    """Append/update this job's last-run status. Best-effort; never raises."""
    lock = None
    try:
        import fcntl
        STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
        lock = open(str(STATUS_PATH) + _LOCK_SUFFIX, "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
    except Exception:
        lock = None                        # no lock is worse, but not fatal
    try:
        data, problem = _read_status()
        if data is None:
            for _ in range(3):             # the truncation window is tiny
                time.sleep(0.05)
                data, problem = _read_status()
                if data is not None:
                    break
        if data is None:
            # Still unreadable. Keep it: an overwrite here is exactly the bug.
            try:
                import shutil
                shutil.copy2(STATUS_PATH,
                             f"{STATUS_PATH}.corrupt-{int(time.time())}")
            except Exception:
                pass
            data = {}
        previous = data.get(name, {})
        data[name] = {
            "last_run": datetime.now().isoformat(timespec="seconds"),
            "epoch": int(time.time()),
            "ok": bool(ok),
            "note": (note or "")[:200],
        }
        if ok:
            data[name]["last_success"] = data[name]["last_run"]
            data[name]["last_success_epoch"] = data[name]["epoch"]
        else:
            for field, legacy in (("last_success", "last_run"), ("last_success_epoch", "epoch")):
                value = previous.get(field, previous.get(legacy) if previous.get("ok") else None)
                if value is not None:
                    data[name][field] = value
        _write_status_atomic(data)
    finally:
        if lock is not None:
            try:
                lock.close()
            except OSError:                # S740: only what a real close can raise
                pass


def acknowledge(name, why):
    """Mark a failed row as handled, for a failure whose evidence has been read.

    S542: a weekly job's failure otherwise re-alerts daily for up to a week after
    it was dealt with. record() rebuilds the row, so the next run's real result
    replaces this, and an overdue job still alerts. Returns True if a row was marked.
    """
    import fcntl
    STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(str(STATUS_PATH) + _LOCK_SUFFIX, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data, _problem = _read_status()
        row = (data or {}).get(name)
        if not row or row.get("ok"):
            return False
        row["handled"] = why[:160]
        _write_status_atomic(data)
    return True


def _here():
    """Display name of the node this is running on (CIRRUS/CUMULUS/STRATUS)."""
    try:
        env = os.environ.get("TARGET_ENV", "dev")
        prof = json.loads((Path.home() / "projects/cirrus-digest/config/node_profiles.json").read_text())
        return prof.get(env, {}).get("node", "CIRRUS")
    except Exception:
        return "CIRRUS"


def _load_local():
    try:
        return json.loads(STATUS_PATH.read_text())
    except Exception:
        return {}


def _fetch_remote(_run=None):
    """Read CUMULUS's jobs-status.json over the read-only SSH link (S57). Returns
    the parsed dict, or None if the box is unreachable (never raises).

    S111: `_run` is a test seam. This branch survived every mutation because
    nothing could reach it without an ssh — and it is the branch that decides
    whether a whole box reads as "unreachable" or as garbage. Returning None is
    load-bearing: summarize() turns it into "can't confirm", NOT into overdue.
    """
    runner = _run or (lambda argv: subprocess.run(
        argv, capture_output=True, text=True, timeout=15))
    try:
        r = runner(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
             REMOTE_HOST, f"cat {REMOTE_STATUS}"])
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout)
    except Exception:
        pass
    return None


def review_pending(name, rec):
    """A finished renewal review still needs attention; never turn it green."""
    note = rec.get('note') or ''
    if name in ('foundationrenewal', 'foundationrenewalcumulus'):
        return not rec.get('ok') and note.startswith('completed_review; ')
    if name != 'foundationrenewalauto' or rec.get('ok'):
        return False
    import re
    match = re.fullmatch(r'reviewed=(\d+) renewed=(\d+) held=(\d+) evidence_pending=(\d+) packets=(\d+)', note)
    if not match:
        return False
    reviewed, renewed, held, pending, packets = map(int, match.groups())
    return reviewed > 0 and packets > 0 and (held > 0 or pending > 0)


def _row(name, cad_h, rec, now, tag="", declared_since=None):
    """Pure evaluation of one job's record -> (line, good). Testable offline."""
    if not rec:
        # S150. "No run recorded yet" used to be NEUTRAL forever, which made a
        # job that NEVER STARTS indistinguishable from one that is merely new.
        # That is the worst moment to be blind: a scheduled job's first run is
        # exactly when it is most likely to be misconfigured, and the failure
        # leaves no trace to notice.
        #
        # Found on 2026-09-11 with clientcontact -- a monitor whose entire
        # purpose is noticing silence, which would itself have failed silently
        # if its launchd agent had not loaded. `overdue_jobs` has the same hole
        # and for the same stated reason: from the LEDGER alone, "never ran" and
        # "does not run on this box" look identical.
        #
        # The stamp is what separates them. Once a job has been DECLARED here
        # for longer than its own cadence and still has no row, it is not new
        # any more -- it is not running.
        if declared_since and (now - declared_since) > cad_h * 3600:
            hrs = (now - declared_since) / 3600.0
            return (f"⚠️ {name}{tag}: DECLARED BUT NEVER RAN — no run in the "
                    f"{hrs:.0f}h since it was added, cadence {cad_h}h. Its "
                    f"schedule never fired, or it fires and never reaches "
                    f"record()."), False
        return f"• {name}{tag}: no run recorded yet", None
    age_h = (now - rec.get("epoch", 0)) / 3600.0
    overdue = age_h > cad_h
    good = bool(rec.get("ok")) and not overdue
    if rec.get("handled") and not rec.get("ok") and not overdue:
        return f"☑️ {name}{tag}: {rec.get('last_run', '?')[:16]} failed, handled — {rec['handled']}", True
    mark = "✅" if good else "⚠️"
    state = " OVERDUE" if overdue else (" FAILED" if not rec.get("ok") else "")
    if (not overdue and name in ('foundationrenewal', 'foundationrenewalcumulus')
            and review_pending(name, rec)):
        # S724 (Buddy 12-08): the 04:40/04:50 builders hand every completed packet
        # to the 10:00 automatic review (foundationrenewalauto), which renews it or
        # warns on its own row. Warning here too fired every renewal morning before
        # that review had run. Neutral (None), never green: EXPIRED, failed
        # delivery and missing fixtures carry no completed_review prefix and fail.
        return (f"⏳ {name}{tag}: {rec.get('last_run', '?')[:16]} packet ready for the "
                f"10:00 automatic review (foundationrenewalauto reports the result)"), None
    if not overdue and review_pending(name, rec):
        state = " REVIEW NEEDED (completed)"
    # S83: the note used to render ONLY when the row was already bad, so a run
    # that succeeded WHILE degraded printed a bare tick. On 2026-08-28 the
    # alopecia collector recorded "100 found, 0 new, 1 source error(s)" and
    # jobscheck showed "✅ alopeciacollect" — medRxiv had refused the
    # connection and the report could not say so. The notes are one-liners the
    # jobs already write; showing them costs a few characters and is the
    # difference between "it ran" and "it ran, and here is what it did".
    raw = (rec.get("note") or "").strip()
    note = f" — {raw if not good else raw[:70]}" if raw else ""
    return f"{mark} {name}{tag}: {rec.get('last_run', '?')[:16]}{state}{note}", good


def _declared(now, names, path=None, write=True):
    """First time each declared job was seen with no run on record.

    S150. Returns {name: epoch}. Stamps any name not already present; drops
    names no longer declared so a removed job does not haunt the file. Best
    effort in both directions -- an unreadable or unwritable stamp file must
    degrade to "everything looks new" (neutral), never to a false accusation
    that a job has stopped.
    """
    path = path or DECLARED_PATH
    try:
        data = json.loads(Path(path).read_text())
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    data = {k: v for k, v in data.items() if k in names and isinstance(v, int)}
    added = False
    for n in names:
        if n not in data:
            data[n] = now
            added = True
    if write and added:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            tmp = str(path) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=1)
                f.flush(); os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            pass
    return data


# S825: jobs switched off on purpose. businessideascan was on hold from 12-17 (docs/evaluations/
# s770-configd-repair), and jobs_check reported it OVERDUE every day from 12-22. Listed by hand with
# the date, so a job disabled by accident still warns. A run recorded after the date is judged as usual.
ON_HOLD = {"businessideascan": ("2026-12-22", "on hold since 12-17")}


def on_hold(name, rec):
    since, why = ON_HOLD.get(name, (None, None))
    return why if since and str((rec or {}).get("last_run") or "")[:10] < since else None


def summarize(_local=None, _node=None, _fetch=None, _declared_path=None, _paused=None):
    """Return (lines, all_ok).

    S111: the three underscore parameters are TEST SEAMS and default to the
    live sources, so every existing caller is unchanged. Before them this
    function could not be called offline at all, and its two branches — "remote
    box unreachable" and "one bad job makes the run not-ok" — survived every
    mutation. Those are the two the whole ledger rests on.

    Node-aware (S57): jobs in REMOTE_JOBS now run on CUMULUS, so when this runs on
    CIRRUS their status is read from CUMULUS's ledger over the SSH link and tagged
    "(CUMULUS)". If CUMULUS is unreachable, those jobs are reported neutrally
    ("can't confirm") rather than falsely OVERDUE. On CUMULUS itself, everything is
    read locally. all_ok is False only if a KNOWN job is overdue or last-run failed;
    a not-yet-recorded or unconfirmable job is neutral.
    """
    local = _load_local() if _local is None else _local
    node = _here() if _node is None else _node
    use_remote = node == "CIRRUS"
    remote = (_fetch or _fetch_remote)() if use_remote else None
    now = int(time.time())
    lines, all_ok = [], True
    # S150: only jobs with NO row are stamped -- a job that has ever run needs no
    # first-sighting, and stamping it would keep the file growing for nothing.
    missing = [n for n, _ in CADENCE_H.items()
               if not ((remote if (use_remote and n in REMOTE_JOBS) else local)
                       or {}).get(n)]
    seen_first = _declared(now, missing, path=_declared_path)
    from intake_maintenance import held
    # S348: _paused is a test seam like the others; None reads the real maintenance file.
    paused = held(Path(__file__).resolve().parent, 'paused_jobs') if _paused is None else set(_paused)
    for name, cad_h in CADENCE_H.items():
        if name in paused:
            lines.append(f"⏸ {name}: planned maintenance; not executed")
            continue
        is_remote = use_remote and name in REMOTE_JOBS
        if is_remote and remote is None:
            lines.append(f"• {name} (CUMULUS): unreachable — can't confirm")
            continue
        src = remote if is_remote else local
        if on_hold(name, (src or {}).get(name)):
            lines.append(f"⏸ {name}: {on_hold(name, (src or {}).get(name))}; switched off on purpose")
            continue
        line, good = _row(name, cad_h, (src or {}).get(name), now,
                          tag=" (CUMULUS)" if is_remote else "",
                          declared_since=seen_first.get(name))
        if good is False:
            all_ok = False
        lines.append(line)
    return lines, all_ok


def _selftest_record(ck):
    """S141 — record() must never destroy the rows it did not write.

    Every case below is the real incident: a shared file, one truncating
    writer, and rows that vanished while their jobs kept running.
    """
    import tempfile, json as _j, threading
    from pathlib import Path as _P
    g = globals()
    saved = g["STATUS_PATH"]
    d = _P(tempfile.mkdtemp())
    try:
        g["STATUS_PATH"] = d / "jobs-status.json"     # T32: never the live file
        # S506: keep the descriptor alive so GC cannot hide a missing close.
        from unittest.mock import patch
        import builtins
        real_open = builtins.open
        locks = []
        def _test_tracked_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            if str(path) == str(g["STATUS_PATH"]) + _LOCK_SUFFIX:
                locks.append(handle)
            return handle
        with patch("builtins.open", _test_tracked_open):
            record("lock_probe", True, "fictional test")
        ck("record: closes its acquired lock before returning",
           len(locks) == 1 and locks[0].closed)
        for handle in locks:
            handle.close()
        # S740: a lock file that cannot be opened leaves lock None. record() must still
        # write the row and must not raise (it once survived a probe that closed None).
        def _test_lock_refused(path, *args, **kwargs):
            if str(path) == str(g["STATUS_PATH"]) + _LOCK_SUFFIX:
                raise PermissionError("fictional: lock file refused")
            return real_open(path, *args, **kwargs)
        try:
            with patch("builtins.open", _test_lock_refused):
                record("lock_refused", False, "fictional test")
            raised = None
        except Exception as e:
            raised = e
        ck("record: with no lock it still writes the row and never raises",
           raised is None
           and _j.loads(g["STATUS_PATH"].read_text()).get("lock_refused", {}).get("ok") is False)
        three = {j: {"last_run": "x", "epoch": 1, "ok": True, "note": ""}
                 for j in ("accesscheck", "alopeciacollect", "hoaleads")}

        # 1. THE BUG, stated honestly. Rows already gone from the disk cannot
        #    be brought back -- once a truncated file is all that exists, the
        #    history is lost. What is fixable is the two things that CAUSED it:
        #    creating the window (check 5), and treating a file we could not
        #    read as one that was legitimately empty. So an empty file must be
        #    handled as CORRUPTION -- kept, and visibly so -- and never
        #    confused with the missing file in check 3, which really is {}.
        g["STATUS_PATH"].write_text(_j.dumps(three))
        g["STATUS_PATH"].write_text("")               # a truncated file
        record("intake", True, "a normal run")
        ck("record: an EMPTY file is corruption, not an empty ledger — kept, "
           "not silently accepted",
           len(list(d.glob("jobs-status.json.corrupt-*"))) == 1
           and "intake" in _j.loads(g["STATUS_PATH"].read_text()))
        for c in d.glob("jobs-status.json.corrupt-*"):
            c.unlink()

        # S348. last_success is what a monitor reads to say "last good run was
        #   N hours ago" after failures; L310/L316 survived every mutation.
        g["STATUS_PATH"].write_text("{}")
        record("snow", True, "good")
        _row1 = _j.loads(g["STATUS_PATH"].read_text())["snow"]
        ck("record: a successful run stamps last_success = its own last_run",
           _row1.get("last_success") == _row1["last_run"]
           and _row1.get("last_success_epoch") == _row1["epoch"])
        _good = dict(_row1, last_success="2026-01-01T00:00:00", last_success_epoch=111)
        g["STATUS_PATH"].write_text(_j.dumps({"snow": _good}))
        record("snow", False, "broke")
        _row2 = _j.loads(g["STATUS_PATH"].read_text())["snow"]
        ck("record: a failed run keeps the PREVIOUS last_success, not its own time",
           _row2["ok"] is False and _row2.get("last_success") == "2026-01-01T00:00:00"
           and _row2.get("last_success_epoch") == 111)
        g["STATUS_PATH"].write_text(_j.dumps(
            {"snow": {"last_run": "2025-12-31T09:00:00", "epoch": 99, "ok": True, "note": ""}}))
        record("snow", False, "broke")
        _row3 = _j.loads(g["STATUS_PATH"].read_text())["snow"]
        ck("record: a legacy ok row (no last_success) seeds it from its last_run",
           _row3.get("last_success") == "2025-12-31T09:00:00"
           and _row3.get("last_success_epoch") == 99)
        g["STATUS_PATH"].write_text(_j.dumps(
            {"snow": {"last_run": "2025-12-31T09:00:00", "epoch": 99, "ok": False, "note": ""}}))
        record("snow", False, "still broken")
        ck("record: a job that has never succeeded gets NO last_success field",
           "last_success" not in _j.loads(g["STATUS_PATH"].read_text())["snow"]
           and "last_success_epoch" not in _j.loads(g["STATUS_PATH"].read_text())["snow"])

        # 2. Corruption is preserved, never silently replaced.
        g["STATUS_PATH"].write_text("{not json at all")
        record("intake", True, "x")
        ck("record: an unparseable file is COPIED ASIDE before starting fresh",
           len(list(d.glob("jobs-status.json.corrupt-*"))) == 1)
        ck("record: ...and the run is still recorded",
           "intake" in _j.loads(g["STATUS_PATH"].read_text()))

        # 3. No file at all is legitimately empty -- that must still work.
        for c in d.glob("jobs-status.json.corrupt-*"):
            c.unlink()
        g["STATUS_PATH"].unlink()
        record("first", True, "")
        ck("record: a missing file is created, not treated as corruption",
           list(_j.loads(g["STATUS_PATH"].read_text())) == ["first"])
        ck("record: ...and a MISSING file leaves no .corrupt copy, unlike a "
           "damaged one — the two must not be conflated",
           not list(d.glob("jobs-status.json.corrupt-*")))

        # 3b. A TRANSIENT failure that recovers on retry must NOT be treated as
        #     corruption. This is the entire point of the retry loop, and until
        #     S141's mutation probe nothing tested it: mutating the retry gate
        #     away left every check passing, which means the suite could not
        #     tell a working retry from a missing one.
        g["STATUS_PATH"].write_text(_j.dumps(three))
        real_read = g["_read_status"]
        calls = {"n": 0}

        def _flaky():
            calls["n"] += 1
            return (None, "transient") if calls["n"] == 1 else real_read()

        g["_read_status"] = _flaky
        try:
            record("after_blip", True, "")
        finally:
            g["_read_status"] = real_read
        got = _j.loads(g["STATUS_PATH"].read_text())
        ck("record: a transient read failure RECOVERS on retry",
           calls["n"] > 1 and "after_blip" in got)
        ck("record: ...and recovering keeps the other rows, with no .corrupt copy",
           set(got) >= set(three)
           and not list(d.glob("jobs-status.json.corrupt-*")))

        # 4. Concurrency: two writers must not lose each other. This is the
        #    quieter half of the same bug -- a row going stale while its job
        #    runs fine.
        g["STATUS_PATH"].write_text(_j.dumps(three))
        names = [f"j{i}" for i in range(12)]
        ts = [threading.Thread(target=record, args=(n, True, "")) for n in names]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        got = _j.loads(g["STATUS_PATH"].read_text())
        ck("record: 12 concurrent writers all survive, and so do the originals",
           set(got) >= set(names) | set(three))

        # 5. A reader must NEVER catch a half-written file -- that window is
        #    what created the torn read in the first place.
        #
        #    The payload is deliberately LARGE. The first version of this check
        #    used a handful of tiny rows and PASSED against a mutant with the
        #    atomic write removed: a small write_text() finishes too fast for a
        #    python reader to land inside it, so the check could not fail and
        #    was therefore not a check. ~300 padded rows widen the window until
        #    a non-atomic write is caught every time.
        big = {f"pad{i}": {"last_run": "x", "epoch": 1, "ok": True,
                           "note": "y" * 180} for i in range(300)}
        g["STATUS_PATH"].write_text(_j.dumps(big, indent=2))
        bad = []
        stop = threading.Event()

        reads = []

        def _torn(raw):
            """True if this text is a HALF-written ledger."""
            return bool(raw.strip()) and not raw.rstrip().endswith("}")

        seen_one = threading.Event()

        def _reader():
            while not stop.is_set():
                try:
                    raw = g["STATUS_PATH"].read_text()
                    reads.append(1)
                    if _torn(raw):
                        bad.append(raw[-40:])
                    seen_one.set()
                except Exception:
                    pass

        # S156 POSITIVE CONTROL, and it runs FIRST. Leave a deliberately
        # half-written file sitting still and let the SAME reader loop run at
        # it. If the torn-file branch is dead the concurrent phase below cannot
        # tell -- a correct writer never hands it a torn read to miss, so the
        # branch could be deleted and every assertion would stay green.
        g["STATUS_PATH"].write_text('{"a": 1')
        r0 = threading.Thread(target=_reader)
        r0.start()
        seen_one.wait(2.0)          # bounded, and branch-free: a polling loop
        stop.set()                  # here would itself become a mutant nobody
        r0.join()                   # can kill (S156)
        ck("record: the reader's torn-file branch FIRES on a genuinely torn "
           "file — without this, 'never saw a partial file' could be a branch "
           "that never runs", bool(bad))
        bad.clear(); reads.clear(); stop.clear()

        g["STATUS_PATH"].write_text(_j.dumps(big, indent=2))
        r = threading.Thread(target=_reader)
        r.start()
        try:
            for i in range(30):
                record(f"w{i}", True, "z" * 180)
        finally:
            stop.set()
            r.join()
        ck("record: a concurrent reader never sees a partial file", not bad)
        # S156: the line above passes just as happily if the reader never ran
        # or could not recognise a torn file -- a mutation probe found exactly
        # that, twice. Pin both halves, so "saw nothing wrong" cannot be the
        # same as "looked at nothing".
        ck("...and that reader ACTUALLY READ — otherwise the line above is a "
           "check that cannot fail", len(reads) > 0)
        ck("...and its torn-file test can tell a half-written file from a "
           "whole one, in both directions",
           _torn('{"a": 1') and not _torn('{"a": 1}\n'))

        #    ...and the check above cannot PROVE atomicity: in one process the
        #    GIL means the reader is never scheduled inside a C-level write, so
        #    it passes against a non-atomic mutant too. A check that cannot
        #    fail is not a check (T78), so pin the property that actually
        #    distinguishes the two, deterministically: os.replace swaps in a
        #    NEW file, while write_text truncates the existing one in place.
        #    Different inode == the reader could only ever have had the old
        #    complete file or the new complete one.
        ino_before = g["STATUS_PATH"].stat().st_ino
        record("inode-probe", True, "")
        ck("record: the write REPLACES the file (new inode), never truncates "
           "it in place — this is what removes the torn-read window",
           g["STATUS_PATH"].stat().st_ino != ino_before)

        # 6. No temp files left behind.
        ck("record: no .tmp- droppings left in the log dir",
           not list(d.glob("*.tmp-*")))
    finally:
        g["STATUS_PATH"] = saved


def _selftest_sources(ck):
    """S156 — _read_status(), _declared(), and record()'s retry loop.

    Every branch below survived the mutation probe, all for one reason: the
    suite reached these only THROUGH record() and summarize(), where a wrong
    answer is absorbed and the end state looks identical either way. A missing
    file mis-read as "unreadable" still ends up as {}; a retry loop that spins
    three times instead of stopping at one still writes the same row. An
    outcome-only test cannot see any of that, so these call the functions.
    """
    import tempfile as _tf, json as _j, shutil as _sh
    from pathlib import Path as _P
    g = globals()
    saved_path, saved_read = g["STATUS_PATH"], g["_read_status"]
    d = _P(_tf.mkdtemp())
    try:
        sp = d / "jobs-status.json"
        g["STATUS_PATH"] = sp                      # T32: never the live file

        # _read_status: four inputs, four DIFFERENT answers. "No file yet" and
        # "a file I cannot trust" are opposite claims and record() branches on
        # which one it got, so it is not enough that both return something falsy.
        ck("_read_status: a MISSING file is an empty ledger, not a problem",
           _read_status() == ({}, ""))

        sp.write_text("   \n")
        _dd, _pp = _read_status()
        ck("_read_status: an EMPTY file is untrusted", _dd is None)
        ck("...and is named EMPTY, not unparseable — a truncated write and a "
           "corrupted one are different incidents", "empty" in _pp)

        sp.write_text("{not json")
        _dd, _pp = _read_status()
        ck("_read_status: unparseable is untrusted, and named so",
           _dd is None and "unparseable" in _pp)

        sp.write_text('{"j": {"ok": true}}')
        ck("_read_status: a good file parses, with no problem reported",
           _read_status() == ({"j": {"ok": True}}, ""))

        # record()'s retry loop leaves no trace in the result -- the row written
        # is the same however many times it read -- so count the READS.
        sp.write_text('{"old": {"ok": true}}')
        _n = []

        def _counting():
            _n.append(1)
            return saved_read()

        g["_read_status"] = _counting
        record("j", True, "")
        ck("record: a healthy read is NOT retried — one read, no sleep loop",
           len(_n) == 1)

        # A failure that only clears on the SECOND retry must still recover:
        # giving up early abandons a file that was about to be fine.
        _seq = [(None, "boom"), (None, "boom"), ({"old": {}}, "")]
        _n.clear()

        def _flaky():
            _n.append(1)
            return _seq[min(len(_n) - 1, len(_seq) - 1)]

        g["_read_status"] = _flaky
        record("k", True, "")
        ck("record: a read that needs TWO retries still recovers — exactly "
           "three reads, no more and no fewer", len(_n) == 3)
        ck("...and leaves no .corrupt copy, because it never actually gave up",
           not list(d.glob("*.corrupt-*")))
    finally:
        g["STATUS_PATH"], g["_read_status"] = saved_path, saved_read
        _sh.rmtree(d, ignore_errors=True)

    # _declared: the stamp file behind S150's "never ran" verdict.
    d2 = _P(_tf.mkdtemp())
    try:
        dp = d2 / "declared.json"

        dp.write_text('["not", "a", "dict"]')
        ck("_declared: a non-dict stamp file degrades to fresh stamps rather "
           "than raising — a bad stamp file must never accuse a job",
           _declared(500, ["a"], path=dp) == {"a": 500})

        # Nothing new => nothing written. The marker is dropped by the filter,
        # so it can only still be on disk if no rewrite happened.
        dp.write_text(_j.dumps({"a": 500, "ZZdropme": 9}))
        _declared(600, ["a"], path=dp)
        ck("_declared: writes NOTHING when no name is new",
           "ZZdropme" in dp.read_text())

        _declared(600, ["a", "b"], path=dp)
        _disk = _j.loads(dp.read_text())
        ck("...and DOES write as soon as a new name appears",
           _disk.get("b") == 600 and "ZZdropme" not in _disk)
    finally:
        _sh.rmtree(d2, ignore_errors=True)


def selftest():
    """Offline: verify _row's overdue/failed/ok/neutral evaluation."""
    now = 1_000_000
    hr = 3600
    fails = 0

    def ck(label, cond):
        nonlocal fails
        print(f"  [{'OK ' if cond else 'FAIL'}] {label}")
        fails += 0 if cond else 1

    # S542: a handled failure stops alerting, but never hides a missed run.
    _h = {"epoch": now - hr, "ok": False, "handled": "read the receipt", "last_run": "x"}
    ck("handled failure is not an alert", _row("j", 26, _h, now)[1] is True)
    ck("handled failure still says it failed", "failed, handled" in _row("j", 26, _h, now)[0])
    ck("handled but overdue still alerts", _row("j", 26, dict(_h, epoch=now - 27 * hr), now)[1] is False)
    import tempfile
    with tempfile.TemporaryDirectory() as _t:
        _real = globals()["STATUS_PATH"]
        globals()["STATUS_PATH"] = Path(_t) / "s.json"
        try:
            record("j", False, "x")
            ck("a failed row can be marked handled", acknowledge("j", "why") is True)
            ck("the mark is stored", _load_local()["j"]["handled"] == "why")
            record("j", False, "again")
            ck("the next run replaces the mark", "handled" not in _load_local()["j"])
            record("j", True, "fine")
            ck("a healthy row refuses the mark", acknowledge("j", "why") is False)
            ck("an unknown job refuses the mark", acknowledge("nope", "why") is False)
        finally:
            globals()["STATUS_PATH"] = _real
    # S102. Two placement assertions, in both directions. A name in CADENCE_H
    # that runs on CUMULUS but is missing from REMOTE_JOBS reads as "never ran"
    # on CIRRUS forever; a name that runs on BOTH boxes must NOT be in it, or
    # CIRRUS would report CUMULUS's copy and go blind to its own.
    ck("accesscheck is read from CUMULUS — it runs on cumulus1 (S101)",
       "accesscheck" in REMOTE_JOBS)
    ck("intake is NOT remote — both boxes run their own, on SEPARATE mailboxes",
       "intake" in CADENCE_H and "intake" not in REMOTE_JOBS)
    ck("both dry-run ledger names are watched on the correct host",
       CADENCE_H.get("autoupdate") == 26 and CADENCE_H.get("autoupdatecumulus") == 26
       and "autoupdatecumulus" in REMOTE_JOBS and "autoupdate" not in REMOTE_JOBS)
    ck("every REMOTE_JOBS name has a cadence, or it is never checked at all",
       REMOTE_JOBS <= set(CADENCE_H))

    _, g = _row("j", 26, {"epoch": now - 2 * hr, "ok": True, "last_run": "x"}, now)
    ck("fresh + ok -> good", g is True)
    _, g = _row("j", 26, {"epoch": now - 48 * hr, "ok": True, "last_run": "x"}, now)
    ck("stale beyond cadence -> overdue (not good)", g is False)
    _, g = _row("j", 26, {"epoch": now - 2 * hr, "ok": False, "last_run": "x"}, now)
    ck("recent but failed -> not good", g is False)
    line, g = _row("j", 26, None, now)
    ck("no record -> neutral (None)", g is None and "no run recorded" in line)

    # ---- S150: "never ran" must stop being neutral FOREVER ------------------
    # Found with clientcontact on 2026-09-11: a monitor whose entire purpose is
    # noticing silence would itself have failed silently if its launchd agent
    # had not loaded. A job's FIRST run is when it is most likely to be
    # misconfigured, and that failure leaves no row to notice.
    line, g = _row("j", 26, None, now, declared_since=now - 2 * hr)
    ck("declared 2h ago, cadence 26h -> still NEUTRAL, not an accusation",
       g is None)
    line, g = _row("j", 26, None, now, declared_since=now - 30 * hr)
    ck("declared 30h ago with cadence 26h -> FAILS, it is not new any more",
       g is False and "NEVER RAN" in line)
    ck("...and the line says how long, so it is actionable", "30h" in line)
    line, g = _row("j", 168, None, now, declared_since=now - 30 * hr)
    ck("a WEEKLY job declared 30h ago is still new -- cadence is per job",
       g is None)
    # A job that HAS run is untouched by any of this.
    line, g = _row("j", 26, {"epoch": now - hr, "ok": True, "last_run": "x"},
                   now, declared_since=now - 999 * hr)
    ck("a job that has run ignores the stamp entirely", g is True)

    # the stamp store itself
    import tempfile as _tf
    _d = Path(_tf.mkdtemp()) / "declared.json"
    st = _declared(now, ["a", "b"], path=_d)
    ck("first sighting stamps every declared name", st == {"a": now, "b": now})
    st2 = _declared(now + 500, ["a", "b"], path=_d)
    ck("a second sighting does NOT move the stamp (or it could never age out)",
       st2 == {"a": now, "b": now})
    st3 = _declared(now + 500, ["a"], path=_d)
    ck("a name no longer declared is dropped, not left to haunt the file",
       st3 == {"a": now})
    _d.write_text("{ not json")
    ck("an unreadable stamp file degrades to 'all new', never to an accusation",
       _declared(now, ["a"], path=_d, write=False) == {"a": now})

    # S83: a healthy row must still carry what the job reported about itself.
    line_ok, g_ok = _row("x", 26, {"epoch": now - hr, "ok": True,
                                   "last_run": "2026-08-28T05:45:09",
                                   "note": "100 found, 0 new, 1 source error(s)"}, now)
    ck("a HEALTHY row still shows its note (the degraded-but-ok case)",
       g_ok is True and "1 source error(s)" in line_ok)
    line, _ = _row("billsnow", 999, {"epoch": now, "ok": True, "last_run": "x"}, now,
                   tag=" (CUMULUS)")
    ck("remote tag renders", "(CUMULUS)" in line)

    # ---- S81: invariants about the TABLE, not just about _row ----------------
    # Every check above passed for years while the table itself was the broken
    # part: hoaleads was watched at a weekly tolerance though it runs daily,
    # and opportunityscout wrote a status nothing read. Mechanics were tested;
    # the contents never were.

    # A job is only watched if it is in BOTH structures. A REMOTE_JOB missing
    # from CADENCE_H is read off CUMULUS and then never looked at.
    orphans = sorted(REMOTE_JOBS - set(CADENCE_H))
    ck(f"every REMOTE_JOB is also in CADENCE_H (orphans: {orphans})", not orphans)

    # The specific regression. 24*8 here would mean a daily job may vanish for
    # a week and still print a tick.
    ck("hoaleads is watched at a DAILY tolerance, not weekly",
       CADENCE_H.get("hoaleads", 0) <= 30)
    ck("opportunityscout is watched at all", "opportunityscout" in CADENCE_H)
    ck("opportunityscout is read from the box it runs on",
       "opportunityscout" in REMOTE_JOBS)

    # No entry may be looser than a month unless it is genuinely monthly --
    # a large number here is how a blind spot hides in plain sight.
    loose = sorted(k for k, v in CADENCE_H.items()
                   if v > 24 * 16 and k not in ("stratusreview", "hoacountyrefresh"))  # both monthly
    ck(f"no job is watched at a tolerance over ~16d (loose: {loose})", not loose)

    # ---- S81: does every watched job have a WRITER? ----------------------
    # The other half of the loop, and a genuinely silent hole. A key in
    # CADENCE_H whose job never calls record() reads as "no run recorded yet"
    # -> good is None -> NEUTRAL -> all_ok stays True, forever. Adding a job to
    # this table without wiring its record() call therefore looks exactly like
    # a healthy job, which is the same failure the whole table exists to catch.
    # placement.py's coverage check cannot see this: it compares the table to
    # the SCHEDULE, and both sides would be satisfied.
    here = Path(__file__).resolve().parent
    writers = set()
    # RECURSE. The first version globbed the top level plus supervisor/ and
    # reported four false orphans -- billsnow, billnewdev, privacymon and
    # stratusreview all record from subdirectories (snowbrief/, newdev/,
    # privacy/, stratus/). Same shape as T44 itself: the GLOB of a check is its
    # scope, and a scope narrower than reality gives a confident wrong answer.
    _SKIP = {"__pycache__", ".git", ".venv", "venv", "node_modules", "build"}
    _by_file = {}   # script basename -> watched names it records (S254)
    # S100: *.sh TOO. cumulus_state_pull.sh records from bash (it shells out to
    # python3 -c "import job_status; job_status.record(...)"), which is a
    # legitimate pattern -- and this check reported it as an orphan because it
    # only globbed *.py. That is the THIRD time this same check has been wrong
    # for the same reason: the first version read line-by-line and cried wolf on
    # eight wrapped calls, the second globbed too few directories and invented
    # four more. The glob of a check is its scope, and a scope narrower than
    # reality gives a confident wrong answer.
    for f in sorted(list(here.rglob("*.py")) + list(here.rglob("*.sh"))):
        if _SKIP & set(f.parts):
            continue
        try:
            text = f.read_text(errors="ignore")
        except OSError:
            continue
        # Match across the CALL, not per line: these calls routinely wrap, and
        # the first version of this check read line-by-line and reported eight
        # false orphans -- a check that cries wolf on correct code gets
        # switched off, which is worse than not having it.
        for m in re.finditer(r"(?:job_status\.)?(?:record|_log_job)\s*\(",
                             text):
            window = text[m.end(): m.end() + 160]
            for k in CADENCE_H:
                if f'"{k}"' in window or f"'{k}'" in window:
                    writers.add(k)
                    _by_file.setdefault(f.name, set()).add(k)
    # jobscheck/watchdog-style keys would go here if any were read-only; today
    # every watched job is expected to write its own row.
    # S737: writers that live in the Cowork tree beside this repo. Verified
    # wherever that file is present (the dev checkout); a deployed box has no
    # sibling tools/ folder, so there the declaration stands.
    _external = {"aurora": here.parent / "tools/aurora/daily.py",
                 "telegrammorning": here.parent / "runner/telegram_morning.py"}
    for k, src in _external.items():
        if not src.exists() or re.search(r"record\(\s*[\"']%s[\"']" % k, src.read_text(errors="ignore")):
            writers.add(k)
    orphaned = sorted(set(CADENCE_H) - writers)
    # S101: expose the scanned extensions so the selftest can assert the SCOPE,
    # not just today's happy answer. PASS 6 flagged this file as changed without
    # a test change, and it was right: widening the glob to *.sh was a behaviour
    # change that only showed up as "the orphan list happens to be empty now".
    _scan_scope = sorted({f.suffix for f in here.rglob("*") if f.suffix in (".py", ".sh")})
    ck("the writer scan covers BOTH .py and .sh (a shell recorder is legitimate)",
       _scan_scope == [".py", ".sh"])
    ck("cumulusstatepull specifically is found, and it records from bash",
       "cumulusstatepull" in writers)
    ck(f"every watched job has a record() call somewhere (missing: {orphaned})",
       not orphaned)

    # S254 -- the REMOTE_JOBS omission, made a THIRD time. S102 (accesscheck)
    # and S169 (immaculatesaturdayfinal) each added a CUMULUS job to CADENCE_H
    # but not to REMOTE_JOBS, so CIRRUS looked for its row locally, never found
    # it, and the summary went all_ok=False for a job that was fine. The
    # warning comment above REMOTE_JOBS did not stop the second one. The rule
    # it needs: a script run by a systemd .service unit runs on CUMULUS (CIRRUS
    # is launchd plists), so every watched name that script records is remote.
    _on_cumulus = set()
    for unit in here.rglob("*.service"):
        if _SKIP & set(unit.parts):
            continue
        for line in unit.read_text(errors="ignore").splitlines():
            if line.startswith("ExecStart="):
                for arg in line.split():
                    base = arg.rsplit("/", 1)[-1]
                    _on_cumulus |= _by_file.get(base, set())
    # Connector updater intentionally records the same local name on both hosts.
    # Its unit is in this repo, unlike modelhealth; do not redirect CIRRUS to C1.
    # S809: spend_watch.py also runs on both; "spendwatch" is CIRRUS's own row and
    # cumulus1 records "spendwatchcumulus", which is in REMOTE_JOBS.
    _both_local = {"cloudflaredupdate", "serverrequestwatch", "spendwatch"}
    ck("server request watch remains locally watched on each host",
       CADENCE_H.get("serverrequestwatch") == 0.25 and "serverrequestwatch" not in REMOTE_JOBS)
    ck("connector updater remains locally watched on each host",
       CADENCE_H.get("cloudflaredupdate") == 26 and "cloudflaredupdate" not in REMOTE_JOBS)
    _not_remote = sorted(_on_cumulus - REMOTE_JOBS - _both_local)
    # SCOPE: unit FILES in this repo. The cirrus-* units (billsnow, hoaleads,
    # ...) are written by runner install commands, not stored here, so this
    # scan cannot see them -- they are listed in REMOTE_JOBS by hand today. The
    # check below proves the scan sees what it should, so an empty result can
    # never mean "looked at nothing" (T8).
    ck("the .service scan finds repo-unit CUMULUS jobs (tick, saturday, alopecia agent)",
       {"immaculatetick", "immaculatesaturdayfinal", "alopeciaagent"} <= _on_cumulus)
    ck(f"every watched job a CUMULUS .service runs is in REMOTE_JOBS (missing: {_not_remote})",
       not _not_remote)

    # And a daily job that stopped yesterday must actually trip.
    _, g = _row("hoaleads", CADENCE_H["hoaleads"],
                {"epoch": now - 30 * hr, "ok": True, "last_run": "x"}, now)
    ck("hoaleads silent for 30h reads as overdue", g is False)

    # ── S111 — summarize() and _fetch_remote(), the two branches the ledger
    #    rests on. Both survived EVERY mutation (8 of 10) because nothing here
    #    ever called them: the suite tested _row and the tables only. This is
    #    the TEST_GAP finding dev_findings raised on 2026-09-05.
    _now = int(time.time())
    _fresh = {"last_run": "x", "epoch": _now - 60, "ok": True, "note": "fine"}
    _failed = {"last_run": "x", "epoch": _now - 60, "ok": False, "note": "bad"}
    _rj = sorted(REMOTE_JOBS)[0] if REMOTE_JOBS else None
    _lj = next(n for n in CADENCE_H if n not in REMOTE_JOBS)
    # T32 + S155: every summarize() below MUST get its own declared-state file.
    # Without _declared_path these read the LIVE first-sighting stamps, which
    # made the block time-dependent: it passed when written and went red once
    # those stamps aged past S150's "never-ran stops being neutral" window --
    # a failing test that described nothing wrong with the code. It also made
    # "one failed LOCAL job makes the run not-ok" pass for the WRONG reason,
    # since long-missing jobs forced all_ok False on their own.
    import tempfile as _tf
    _dpdir = _tf.mkdtemp()
    _dp = Path(_dpdir) / "declared.json"

    if _rj:
        # The accesscheck shape (S102): an unreachable box must read NEUTRALLY.
        # "can't confirm" and "overdue" are different claims, and reporting the
        # second when you mean the first is how a dead monitor looks like a
        # late one.
        _lines, _ok = summarize(_local={_lj: _fresh}, _node="CIRRUS",
                                _fetch=lambda: None, _declared_path=_dp, _paused=set())
        _rline = [l for l in _lines if _rj in l]
        ck("an unreachable CUMULUS renders the remote job as can't-confirm",
           _rline and "unreachable — can't confirm" in _rline[0])
        ck("...and that does NOT make the run not-ok — unconfirmable is "
           "neutral, not failed",
           _ok is True)

        # The inverse: reachable box -> a real row, not the excuse line.
        _lines, _ok = summarize(_local={_lj: _fresh}, _node="CIRRUS",
                                _fetch=lambda: {_rj: _fresh}, _declared_path=_dp, _paused=set())
        _rline = [l for l in _lines if _rj in l]
        ck("...while a REACHABLE CUMULUS produces a real row instead",
           _rline and "can't confirm" not in _rline[0]
           and "(CUMULUS)" in _rline[0])

        # A remote job that FAILED must still fail the run.
        _lines, _ok = summarize(_local={_lj: _fresh}, _node="CIRRUS",
                                _fetch=lambda: {_rj: _failed}, _declared_path=_dp, _paused=set())
        ck("a FAILED remote job makes the whole run not-ok", _ok is False)

        # On CUMULUS nothing is fetched remotely at all.
        _called = []
        summarize(_local={_lj: _fresh}, _node="CUMULUS",
                  _fetch=lambda: _called.append(1), _declared_path=_dp, _paused=set())
        ck("on CUMULUS the remote fetch is never attempted", _called == [])

    # all_ok aggregation, both directions.
    _lines, _ok = summarize(_local={_lj: _failed}, _node="CUMULUS", _declared_path=_dp,
                            _paused=set())
    ck("one failed LOCAL job makes the run not-ok", _ok is False)
    _lines, _ok = summarize(_local={n: _fresh for n in CADENCE_H},
                            _node="CUMULUS", _declared_path=_dp, _paused=set())
    ck("...and an all-healthy ledger is ok — or the flag is stuck off",
       _ok is True)
    # S348: planned maintenance (L474 survived both ways). A paused job is shown
    # as paused, is not judged, and so cannot fail the run -- while the SAME
    # failed row still fails it when the job is not paused.
    _lines, _ok = summarize(_local={_lj: _failed}, _node="CUMULUS", _declared_path=_dp,
                            _paused={_lj})
    ck("a paused job renders as planned maintenance, not as its failed row",
       any(l.startswith("⏸ %s: planned maintenance" % _lj) for l in _lines)
       and not any(_lj in l and not l.startswith("⏸") for l in _lines))
    ck("...and its failed row does not fail the run while it is paused", _ok is True)
    # S825: a job switched off on purpose is not overdue; one that runs again is judged as usual.
    _hj, (_since, _) = next(iter(ON_HOLD.items()))
    _all = {n: _fresh for n in CADENCE_H}
    _lines, _ok = summarize(_local={**_all, _hj: {"ok": True, "last_run": "2026-01-01T00:00:00", "epoch": 1}},
                            _node="CUMULUS", _declared_path=_dp, _paused=set())
    ck("a job on hold is shown as switched off and does not fail the run",
       _ok is True and any(l.startswith("⏸ %s:" % _hj) for l in _lines))
    _lines, _ok = summarize(_local={**_all, _hj: {"ok": True, "last_run": _since + "T00:00:00", "epoch": 1}},
                            _node="CUMULUS", _declared_path=_dp, _paused=set())
    ck("...and a run after the hold date puts it back under the overdue check", _ok is False)
    __import__("shutil").rmtree(_dpdir, ignore_errors=True)

    # _fetch_remote: the branch that decides "unreachable" vs "garbage".
    class _R:
        def __init__(self, rc, out): self.returncode, self.stdout = rc, out
    ck("_fetch_remote parses a good reply",
       _fetch_remote(_run=lambda a: _R(0, '{"j": {"ok": true}}')) == {"j": {"ok": True}})
    ck("...returns None when ssh FAILS, rather than raising",
       _fetch_remote(_run=lambda a: _R(255, "")) is None)
    ck("...returns None on an EMPTY reply — a blank file is not an empty ledger",
       _fetch_remote(_run=lambda a: _R(0, "   ")) is None)
    ck("...returns None on unparseable JSON rather than propagating",
       _fetch_remote(_run=lambda a: _R(0, "not json")) is None)
    ck("...and never raises even if the runner itself explodes",
       _fetch_remote(_run=lambda a: (_ for _ in ()).throw(OSError("boom"))) is None)
    # The case that separates "checked the exit code" from "parsed whatever came
    # back": a FAILED ssh that still printed valid JSON on stdout. Every other
    # bad input is caught by the json.loads exception either way, so without
    # this the returncode test can be deleted and nothing notices. Trusting
    # stdout from a non-zero exit is how a half-open connection becomes a
    # confident, wrong ledger.
    ck("a FAILED ssh is not trusted even when its stdout parses as JSON",
       _fetch_remote(_run=lambda a: _R(255, '{"j": {"ok": true}}')) is None)

    _selftest_record(ck)
    _selftest_sources(ck)
    # S536: failure_note keeps a short developer phrase and drops anything else.
    for exc, want in [(RuntimeError("no cloud provider"), "failed: RuntimeError: no cloud provider"),
                      (RuntimeError("vllm down"), "failed: RuntimeError: vllm down"),
                      (ValueError("invalid capability rollout file"), "failed: ValueError: invalid capability rollout file"),
                      (RuntimeError(""), "failed: RuntimeError"),
                      (ValueError("Expecting value: line 1 column 1 (char 0)"), "failed: ValueError"),
                      (RuntimeError("GET https://api.example.test/v1?key=x failed"), "failed: RuntimeError"),
                      (KeyError("price"), "failed: KeyError"),
                      (RuntimeError("x" * 61), "failed: RuntimeError")]:
        ck("failure_note(%r) -> %r" % (str(exc)[:30], want), failure_note(exc) == want)
    # S348 (T118): an unknown argument must be refused, never run the suite or
    # exit 0 silently. The child is marked so a mutant that runs the suite for
    # every argument cannot recurse into this check again.
    if not os.environ.get("JOB_STATUS_CLI_PROBE"):
        import subprocess as _sp, sys as _sys
        _cli = _sp.run([_sys.executable, str(Path(__file__).resolve()), "--bogus"],
                       env=dict(os.environ, JOB_STATUS_CLI_PROBE="1"),
                       capture_output=True, text=True, timeout=120)
        ck("an unknown CLI argument is refused non-zero and never runs the suite",
           _cli.returncode != 0 and "PASS" not in _cli.stdout and "usage" in _cli.stderr)
        # S724 (PASS 9 survivor L1304): `--handled` is how sessions and Telewarden
        # mark a read failure. The child gets a temporary HOME, so STATUS_PATH
        # resolves there and the live ledger is never touched (T32).
        import tempfile as _tf
        with _tf.TemporaryDirectory() as _home:
            _p = Path(_home) / STATUS_PATH.relative_to(Path.home())
            _p.parent.mkdir(parents=True)
            _p.write_text(json.dumps({"zzprobe": {"ok": False, "epoch": 1, "last_run": "x", "note": "n"}}))
            _cli = _sp.run([_sys.executable, str(Path(__file__).resolve()), "--handled", "zzprobe", "read it"],
                           env=dict(os.environ, HOME=_home, JOB_STATUS_CLI_PROBE="1"),
                           capture_output=True, text=True, timeout=120)
            ck("S724: --handled marks a failed row (temporary HOME, never the live ledger)",
               _cli.returncode == 0 and json.loads(_p.read_text())["zzprobe"].get("handled") == "read it")
    pending = {'ok':False, 'epoch':100, 'last_run':'synthetic',
               'note':'reviewed=18 renewed=12 held=1 evidence_pending=2 packets=1'}
    label, healthy = _row('foundationrenewalauto',24,pending,101)
    ck('completed review is still unhealthy and visibly needs review',
       healthy is False and 'REVIEW NEEDED (completed)' in label)
    built = {'ok': False, 'epoch': 100, 'last_run': 'synthetic',
             'note': 'completed_review; answer workflow renewal needs review; ran 9 fixtures, 1 gate failures'}
    label, healthy = _row('foundationrenewalcumulus', 24, built, 101)
    ck('S724: a completed packet waits for the 10:00 review: neutral, never green',
       healthy is None and 'packet ready' in label and 'REVIEW NEEDED' not in label)
    ck('S724: an expired or undelivered builder run still fails',
       _row('foundationrenewal', 24, dict(built, note='EXPIRED; ran 9 fixtures'), 101)[1] is False)
    ck('changed renewal records are not relabelled as a completed review',
       not review_pending('foundationrenewalauto',dict(pending,note=pending['note']+' changed_since_packet=1')))
    # S724 (PASS 9 survivors L468, L519): only a failed foundationrenewalauto row
    # is a pending review, and an ordinary good row never says REVIEW NEEDED.
    ck('S724: a successful review run or another job with the same note is not pending',
       not review_pending('foundationrenewalauto', dict(pending, ok=True))
       and not review_pending('billsnow', pending))
    ck('S724: an ordinary good row carries no review label',
       'REVIEW NEEDED' not in _row('billsnow', 24, dict(pending, ok=True, note='sent'), 101)[0])
    print("PASS" if not fails else f"{fails} FAILURE(S)")
    return 1 if fails else 0


if __name__ == "__main__":
    import sys
    # S348 (T118): exactly the two selftest spellings run the suite; anything
    # else is refused non-zero. It used to be `"selftest" in sys.argv`, so an
    # unknown argument exited 0 in silence -- the trap check_can_fail met here.
    if sys.argv[1:] in (["selftest"], ["--selftest"]):
        sys.exit(selftest())
    if len(sys.argv) == 4 and sys.argv[1] == "--handled" and sys.argv[3].strip():
        sys.exit(0 if acknowledge(sys.argv[2], sys.argv[3].strip()) else "no failed row: " + sys.argv[2])
    sys.exit('usage: job_status.py selftest|--selftest | --handled JOB "why"')
