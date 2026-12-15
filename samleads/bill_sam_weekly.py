#!/usr/bin/env python3
"""bill_sam_weekly.py (S554, 2026-11-02): Bill's Monday SAM.gov summary.

Bill asked on 11-02 for a weekly summary of new SAM.gov bids matching the search
we ran for him by hand on 11-01: snow, landscaping, lumber and pallets, nationwide,
with SDVOSB set-asides marked. Buddy approved building it, and a quiet week says so.

Deterministic, with no model calls. Data is SAM.gov's public daily extract, which
needs no account or key. A failed or stale pull fails the run and sends nothing:
"nothing new" must only ever mean a complete file was read.

Usage:
  bill_sam_weekly.py --dry-run             print the email; send and save nothing
  bill_sam_weekly.py --seed YYYY-MM-DD     mark notices posted up to that date seen
  bill_sam_weekly.py --preflight           Sunday check that Monday's run will go through
  bill_sam_weekly.py                       live: email Bill, cc Buddy, once a day
"""
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIGEST_DIR = HERE.parent
sys.path.insert(0, str(DIGEST_DIR))
OUT = HERE / "out"
STATE = OUT / "seen.json"

EXTRACT_URL = ("https://sam.gov/api/prod/fileextractservices/v1/api/download/"
               "Contract%20Opportunities/datagov/ContractOpportunitiesFullCSV.csv?privacy=Public")
TO = "whutchins@knightpropertysvs.com"
CC = None    # S747: Buddy's address comes from config/owner.json on the box, never this file
JOB = "billsam"

REQUIRED = {"NoticeId", "Title", "Sol#", "Office", "PostedDate", "BaseType", "SetASideCode",
            "SetASide", "ResponseDeadLine", "NaicsCode", "ClassificationCode", "PopCity",
            "PopState", "PopCountry", "AwardNumber", "PrimaryContactFullname",
            "PrimaryContactEmail", "Link", "Description"}
MIN_ROWS = 20000          # the file held 69,635 on 11-02; far fewer means a truncated pull
MAX_FILE_AGE_DAYS = 5     # newest PostedDate; covers a weekend plus a slow extract
SEEN_KEEP_DAYS = 180      # a recurring snow contract should alert again next season
MAX_LISTED = 40

# PSC S208 landscaping/groundskeeping, S218 snow removal. NAICS 561730 landscaping.
SERVICE_NAICS = {"561730"}
SERVICE_PSC = {"S208", "S218"}
SERVICE_TITLE = re.compile(r"\b(snow|ice removal|de-?icing|landscap\w*|grounds? ?(maint\w*|keep\w*)"
                           r"|lawn|mowing|turf|sod)\b", re.I)
# Lumber and pallets. A bare "pallet" title is usually equipment (pallet jacks,
# aircraft pallets), so it needs the wood-pallet NAICS; see supply_match.
SUPPLY_NAICS = {"321113", "321912", "321920", "423310"}
SUPPLY_PSC = {"5510", "5520", "5530"}
SUPPLY_TITLE = re.compile(r"\b(lumber|wood(en)? pallets?)\b", re.I)
SUPPLY_PSC_TITLE = re.compile(r"\b(lumber|wood|timber|plywood)\b", re.I)   # not "Animal Bedding"
NOT_BIDDABLE = re.compile(r"notice of intent", re.I)

SDVOSB_CODES = {"SDVOSBC", "SDVOSBS", "VSA", "VSS"}
# Programs Bill's business is not known to qualify for.
EXCLUDED_CODES = {"8A", "8AN", "HZC", "HZS", "WOSB", "WOSBSS", "EDWOSB", "EDWOSBSS", "ISBEE", "IEE"}
DROP_TYPES = ("Award", "Justification", "Sale", "Intent")
US = {"", "USA", "US", "UNITED STATES"}
TIERED = re.compile(r"\btiered\b|cascad|first[- ]tier", re.I)


class DataError(Exception):
    """The file cannot support a true statement about what is new."""


def code(row):
    return re.sub(r'[\[\]"\s]', "", row.get("SetASideCode") or "").upper()


def category(row):
    """snow/landscaping or lumber/pallets, else None."""
    title, naics, psc = row["Title"], row["NaicsCode"].strip(), row["ClassificationCode"].strip().upper()
    if naics in SERVICE_NAICS or psc in SERVICE_PSC:
        return "snow/landscaping"
    if SERVICE_TITLE.search(title) and psc[:1] == "S":
        return "snow/landscaping"
    if naics in SUPPLY_NAICS or SUPPLY_TITLE.search(title):
        return "lumber/pallets"
    if psc in SUPPLY_PSC and SUPPLY_PSC_TITLE.search(title):
        return "lumber/pallets"
    return None


def deadline(row):
    try:
        return datetime.fromisoformat(row["ResponseDeadLine"].strip()[:19])
    except ValueError:
        return None


def posted(row):
    return row["PostedDate"].strip()[:10]


def eligible(row, now):
    """Could Bill's business act on this notice now?"""
    if row["BaseType"].startswith(DROP_TYPES) or row["AwardNumber"].strip():
        return False
    if NOT_BIDDABLE.search(row["Title"]):
        return False
    if code(row) in EXCLUDED_CODES or row["PopCountry"].strip().upper() not in US:
        return False
    due = deadline(row)
    return due is None or due >= now


def keys(row):
    """Each amendment is its own row, and SAM.gov sometimes rewrites the
    solicitation number, so a notice is known by either identity."""
    sol = re.sub(r"[_-]\d+$", "", re.sub(r"\s", "", row["Sol#"]).upper())
    title = re.sub(r"^[a-z]\d{3}--", "", row["Title"].strip().lower())
    title = re.sub(r"[^a-z0-9]+", " ", title).strip()[:60]
    # Place is in the key: one office can run separate snow contracts, and a
    # repeated line costs far less than a lost lead.
    place = "%s,%s" % (row["PopCity"].strip().lower(), row["PopState"].strip().lower())
    named = "t:%s|%s|%s" % (row["Office"].strip().lower(), place, title)
    return (["s:" + sol] if sol else []) + ([named] if title else ["n:" + row["NoticeId"]])


def fetch(path, url=EXTRACT_URL, attempts=3, wait=60):
    """Download the extract to path. Raises DataError when every attempt fails."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for n in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=300) as r, open(path, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        return
                    f.write(chunk)
        except OSError as e:
            print("download attempt %d failed: %s" % (n, type(e).__name__))
            if n < attempts:
                time.sleep(wait)
    raise DataError("download failed after %d attempts" % attempts)


def read_extract(path, now=None):
    """(matching rows newest first, rows read, newest posted date). Raises DataError."""
    now = now or datetime.now()
    csv.field_size_limit(10 ** 8)
    matched, total, newest = [], 0, ""
    with open(path, encoding="cp1252", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        missing = REQUIRED - set(reader.fieldnames or ())
        if missing:
            raise DataError("extract changed shape, missing " + ", ".join(sorted(missing)))
        for row in reader:
            total += 1
            newest = max(newest, posted(row))
            if category(row):
                matched.append(row)
    if total < MIN_ROWS:
        raise DataError("extract held only %d rows" % total)
    if not newest:
        raise DataError("extract has no posted dates")
    age = (now - datetime.fromisoformat(newest)).days
    if age > MAX_FILE_AGE_DAYS:
        raise DataError("extract is stale, newest notice %s" % newest)
    matched.sort(key=posted, reverse=True)
    return matched, total, newest


def _current(seen, now):
    cutoff = (now - timedelta(days=SEEN_KEEP_DAYS)).strftime("%Y-%m-%d")
    return {k: v for k, v in seen.items() if v >= cutoff}


def load_seen(path=None, now=None):
    path = Path(path or STATE)
    if not path.exists():
        return {}
    seen = json.loads(path.read_text())
    return _current(seen, now) if now else seen


def save_seen(seen, now, path=None):
    path = Path(path or STATE)
    path.parent.mkdir(parents=True, exist_ok=True)
    keep = _current(seen, now)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(keep))
    os.replace(tmp, path)


def new_notices(matched, seen, now):
    """(new eligible notices, the keys of everything read). Newest row wins, so an
    amended deadline replaces the old one."""
    fresh, done, touched = [], set(), {}
    for row in matched:
        ks = keys(row)
        known = any(k in seen or k in done for k in ks)
        done.update(ks)
        _touch(touched, row, now)
        if not known and eligible(row, now):
            fresh.append(row)
    return fresh, touched


def _touch(store, row, now):
    """A solicitation number stays known while its row stays in the file. A title
    key ages from the row's own posted date, because SAM.gov keeps old rows for
    years: refreshing it would hide next season's contract under the same title."""
    for k in keys(row):
        if k.startswith("t:"):
            store[k] = max(store.get(k, ""), posted(row))
        else:
            store[k] = now.strftime("%Y-%m-%d")


def _when(row):
    due = deadline(row)
    if not due:
        return "none listed"
    zone = row["ResponseDeadLine"].strip()[19:]
    # Always the year: a standing agreement can run to 2028.
    return due.strftime("%b %d, %Y, %-I:%M %p") + (" (UTC%s)" % zone if zone else "")


def _item(row):
    city = row["PopCity"].strip()
    place = ", ".join(x for x in ("" if city.isdigit() else city, row["PopState"].strip()) if x) or "not listed"
    lines = ["- %s" % " ".join(row["Title"].split())[:120],
             "  %s | Deadline: %s | %s" % (place, _when(row), row["BaseType"].strip()),
             "  Set-aside: %s" % (row["SetASide"].strip() or "none listed")]
    contact = " ".join(x for x in (row["PrimaryContactFullname"].strip(),
                                   row["PrimaryContactEmail"].strip()) if x)
    if contact:
        lines.append("  Contact: " + contact)
    if TIERED.search(row["Description"]):
        lines.append("  The notice mentions tiered competition; check whether it is exclusively SDVOSB.")
    # The file's links use a signed-in workspace path; /opp/ is the public page.
    lines.append("  " + row["Link"].strip().replace("/workspace/contract/opp/", "/opp/"))
    return "\n".join(lines)


def _section(title, rows):
    if not rows:
        return "%s: none new this week.\n" % title
    rows = sorted(rows, key=lambda r: deadline(r) or datetime.max)
    shown = "\n\n".join(_item(r) for r in rows[:MAX_LISTED])
    more = len(rows) - MAX_LISTED
    tail = "\n\n...and %d more on SAM.gov." % more if more > 0 else ""
    return "%s (%d):\n\n%s%s\n" % (title, len(rows), shown, tail)


def compose(fresh, total, newest, now):
    """(subject, body). Plain text only; every value is public SAM.gov data."""
    day = now.strftime("%b %d")
    sd = [r for r in fresh if code(r) in SDVOSB_CODES]
    other = [r for r in fresh if code(r) not in SDVOSB_CODES]
    wood = sum(1 for r in fresh if category(r) == "lumber/pallets")
    footer = ("Search: SAM.gov's public daily data file, %s notices, newest posted %s. Snow, "
              "landscaping, lumber and pallets, nationwide; 8(a), HUBZone and women-owned "
              "set-asides are left out. Deadlines come from that file and can lag an amendment, "
              "so confirm each one on the notice. No bid has been submitted and no contracting "
              "officer has been contacted.\n\n-- CUMULUS" % (format(total, ","), newest))
    if not fresh:
        return ("SAM.gov opportunities - nothing new this week (%s)" % day,
                "Bill,\n\nNothing new this week: no new SAM.gov opportunities matched your search.\n\n"
                + footer)
    subject = "SAM.gov opportunities - %d new this week, %d SDVOSB (%s)" % (len(fresh), len(sd), day)
    body = ["Bill,\n\nNew on SAM.gov since last week: %d, of which %d are SDVOSB or veteran-owned "
            "set-asides and %d are lumber or pallets.\n" % (len(fresh), len(sd), wood),
            _section("SDVOSB and veteran-owned set-asides", sd),
            _section("Small business set-asides and open competition", other), footer]
    return subject, "\n".join(body)


def note_samples():
    """Every note this job writes and how its rule must read it: (label, note,
    productive|zero|blind) for runner/rule_note_lint.py."""
    swept = "swept 69635 notices, newest 2026-11-08"
    return [("a week with new notices", "sent 3 new, " + swept, "productive"),
            ("a quiet week", "quiet week sent: 0 new, " + swept, "zero"),
            ("a stale data file", "failed: extract is stale, newest notice 2026-10-01", "blind"),
            ("a failed send", "failed: send did not complete, swept 69635 notices", "blind")]


def _record(ok, note):
    import job_status
    job_status.record("billsam", ok, note)


def _send(subject, body):
    try:                                      # S747: never send without Buddy copied
        import owner_cc
        cc = owner_cc.resolve(CC, DIGEST_DIR)
    except Exception as e:
        print(f"REFUSED: no usable owner cc ({type(e).__name__}: config/owner.json) — nothing sent.")
        return False
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
        tf.write(body)
    try:
        r = subprocess.run([sys.executable, str(DIGEST_DIR / "send_bid_email.py"), TO, subject, tf.name],
                           cwd=str(DIGEST_DIR), capture_output=True, text=True,
                           env=dict(os.environ, CC_EMAIL=cc))
    finally:
        os.unlink(tf.name)
    print(r.stdout + r.stderr)
    return r.returncode == 0


def run(extract_path, dry=False, now=None, state=None, send=None, record=None, guard=None):
    """One pass over a downloaded extract. Returns a process exit code."""
    now = now or datetime.now()
    send = send or _send
    record = record or _record
    if guard is None:
        import send_guard as guard
    if not dry and guard.already_sent_today(JOB):
        print(guard.blocked_message(JOB, guard.already_sent_today(JOB)))
        return 0
    try:
        matched, total, newest = read_extract(extract_path, now)
    except DataError as e:
        print("FAILED:", e)
        if not dry:
            record(False, "failed: %s" % e)
        return 1
    seen = load_seen(state, now)    # an expired title key must not hide a new contract
    fresh, touched = new_notices(matched, seen, now)
    subject, body = compose(fresh, total, newest, now)
    if dry:
        print("DRY RUN, nothing sent or saved\nSubject: %s\n\n%s" % (subject, body))
        return 0
    if not send(subject, body):
        record(False, "failed: send did not complete, swept %d notices" % total)
        return 1
    # Stamp first: a crash after this cannot mail Bill twice.
    if not guard.mark_sent(JOB, subject):
        print("WARNING: send stamp not written; a restart could re-send.")
    save_seen({**seen, **touched}, now, state)
    swept = "swept %d notices, newest %s" % (total, newest)
    record(True, "sent %d new, %s" % (len(fresh), swept) if fresh else "quiet week sent: 0 new, " + swept)
    return 0


def seed(extract_path, through, now=None, state=None):
    """Mark notices posted on or before `through` as already seen. Sends nothing."""
    now = now or datetime.now()
    matched, _, _ = read_extract(extract_path, now)
    seen = load_seen(state)
    n = 0
    for row in matched:
        if posted(row) <= through:
            n += 1
            _touch(seen, row, now)
    save_seen(seen, now, state)
    return n


# S585 (Buddy, 11-07): a Sunday pre-flight, so Monday's first real run has no
# surprises. It replays Monday with this file's own code, sends and saves nothing.
MIN_SEEN_KEYS = 100       # 668 at the 11-02 seed, 522 after a replayed first run
MAX_NEW_PLAUSIBLE = 60    # the 11-09 replay found 13; far more means a lost baseline
MIN_FREE_BYTES = 1 << 30  # the extract is about 220 MB
TIMER = "cirrus-billsam.timer"


def next_run(now=None):
    """The timer's slot: Monday 05:15, today if it is Monday before then."""
    now = now or datetime.now()
    slot = (now + timedelta(days=(7 - now.weekday()) % 7)).replace(hour=5, minute=15, second=0,
                                                                   microsecond=0)
    return slot if slot > now else slot + timedelta(days=7)


def baseline_problems(state=None):
    path = Path(state or STATE)
    try:
        seen = json.loads(path.read_text())
    except FileNotFoundError:
        return ["baseline %s is missing, so Bill would get every open notice as new" % path.name]
    except ValueError:
        return ["baseline %s is not readable JSON" % path.name]
    n = len(seen) if isinstance(seen, dict) else 0
    if n < MIN_SEEN_KEYS:
        return ["baseline %s holds %d entries, expected %d or more" % (path.name, n, MIN_SEEN_KEYS)]
    return []


def replay(extract_path, when, state=None):
    """(problems, summary): Monday's pass at `when`, then the same file a week
    later, which must list nothing again. Reads the baseline, writes nothing."""
    try:
        matched, total, newest = read_extract(extract_path, when)
    except DataError as e:
        return ["the SAM.gov file would fail Monday's checks: %s" % e], ""
    try:
        seen = load_seen(state, when)
    except ValueError:              # reported by baseline_problems
        seen = {}
    fresh, touched = new_notices(matched, seen, when)
    compose(fresh, total, newest, when)          # raises here, not at 05:15
    problems = []
    if len(fresh) > MAX_NEW_PLAUSIBLE:
        problems.append("Monday would list %d new notices (limit %d), which looks like a lost "
                        "baseline" % (len(fresh), MAX_NEW_PLAUSIBLE))
    later = when + timedelta(days=7)
    kept = _current(_current({**seen, **touched}, when), later)   # what save_seen keeps, aged a week
    again, _ = new_notices(matched, kept, later)
    if again:
        problems.append("%d notices would be listed again the following week" % len(again))
    sd = sum(1 for r in fresh if code(r) in SDVOSB_CODES)
    return problems, "%d new (%d SDVOSB), swept %d notices, newest %s" % (len(fresh), sd, total, newest)


def environment_problems(when, run=subprocess.run, disk=shutil.disk_usage):
    """Timer, disk and mail settings. Prints no setting's value."""
    problems = []
    out = run(["systemctl", "show", TIMER, "-p", "UnitFileState", "-p", "ActiveState",
               "-p", "NextElapseUSecRealtime"], capture_output=True, text=True).stdout
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if (props.get("UnitFileState"), props.get("ActiveState")) != ("enabled", "active"):
        problems.append("%s is not enabled and active (%s/%s)" % (
            TIMER, props.get("UnitFileState", "?"), props.get("ActiveState", "?")))
    elif when.strftime("%Y-%m-%d %H:%M") not in props.get("NextElapseUSecRealtime", ""):
        problems.append("%s next fires %s, not %s" % (
            TIMER, props.get("NextElapseUSecRealtime") or "never", when.strftime("%a %Y-%m-%d %H:%M")))
    if disk(str(OUT)).free < MIN_FREE_BYTES:
        problems.append("under 1 GB free for the 220 MB SAM.gov file")
    mail = run([sys.executable, "-c", "import send_digest as s; print(bool(s.FROM_EMAIL and s.FROM_PASS))"],
               cwd=str(DIGEST_DIR), capture_output=True, text=True)
    if mail.stdout.strip().splitlines()[-1:] != ["True"]:
        problems.append("the mail sender's settings did not load")
    return problems


def preflight(notify, when=None, state=None, extract=None, env=environment_problems, fetcher=fetch):
    """(problems, summary). Telegrams Buddy only about what a Monday retry will
    not fix: a failed download is left to Monday's 3 attempts and the noon rerun."""
    when = when or next_run()
    extract = Path(extract or OUT / "preflight-extract.csv")
    problems = env(when) + baseline_problems(state)
    summary, download = "", None
    try:
        fetcher(extract)
        found, summary = replay(extract, when, state)
        problems += found
    except DataError as e:
        download = "SAM.gov download failed (%s); Monday retries it" % e
    except Exception as e:          # Monday's run would most likely crash the same way
        problems.append("the replay of Monday's run crashed (%s: %s)" % (type(e).__name__, str(e)[:80]))
    finally:
        extract.unlink(missing_ok=True)
    if problems:
        notify("SAM.gov pre-flight: Bill's %s report is at risk -- %s. Fix before then "
               "(samleads/bill_sam_weekly.py --preflight)." % (when.strftime("%a %m-%d %H:%M"),
                                                               "; ".join(problems)))
    problems += [download] if download else []
    for p in problems:
        print("PROBLEM:", p)
    print("preflight for %s: %s" % (when.strftime("%a %Y-%m-%d %H:%M"),
                                    "READY, " + summary if not problems else "AT RISK"))
    return problems, summary


def main(argv):
    OUT.mkdir(parents=True, exist_ok=True)
    if "--preflight" in argv:
        from immaculate_agent import send_telegram
        import job_status
        problems, summary = preflight(send_telegram)
        job_status.record("billsampreflight", not problems,
                          "monday ready: " + summary if not problems
                          else "monday at risk: " + "; ".join(problems)[:300])
        return 1 if problems else 0
    extract = OUT / "extract.csv"
    dry = "--dry-run" in argv
    try:
        fetch(extract)
    except DataError as e:
        print("FAILED:", e)
        if not dry:
            _record(False, "failed: %s" % e)
        return 1
    try:
        if "--seed" in argv:
            through = argv[argv.index("--seed") + 1]
            datetime.fromisoformat(through)
            print("seeded %d notices posted through %s" % (seed(extract, through), through))
            return 0
        return run(extract, dry=dry)
    finally:
        extract.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
