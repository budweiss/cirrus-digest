#!/usr/bin/env python3
"""Buddy's VIDEO: emails -> an LTX-2.5 clip from cumulus2, replied by the box (S660).

Length: 5 seconds, or `-time N` in the subject (1-60, as in create_video; S717).

Buddy's ask (relayed by the S659 session, 2026-11-18): "if I sent an email to
Cumulus inbox, requesting a short video to be created and it could return an
link or .mp file back to my email address?"

- Narrow on purpose: only Buddy's allowlisted address, only a subject that
  starts with "VIDEO", only on a host with config/video-intake.json. No client
  can trigger it (new client-facing behaviour, plus the LTX license's
  real-likeness rules).
- A reply ("Re: VIDEO ...") to a finished clip is a change of that clip (S717,
  Buddy's "increase the length to 30 seconds ... make the video brighter" reply
  had gone to the answer route): his new text goes to the page's "Change this
  one" with the earlier clip as `from`. A reply that matches no finished clip
  is left to the other routes.
- Intake (the one shared poller) calls route() and start_job(); start_job()
  launches `video_intake.py worker RUN` detached, so the poll returns at once.
- The worker submits the subject's description (or the body, when the subject is
  just "VIDEO") as the prompt to the LTX page on cumulus2
  (/api/submit over the cumulus1-cumulus2 link). The page's one-at-a-time
  queue, shared render lock and ltx25_shots.sh memory guard all apply, as does
  the page's lab-window setting.
- When the clip is done: download it, run a local sound check (Whisper on
  this box: are the quoted words spoken?), reply to Buddy only, from this box,
  signed by the box. The mp4 is attached up to 20 MB, else linked. The reply
  says plainly what was and was not checked: lip sync is never machine-checked.
- One reply per request, ever: result.json is written before any retry could
  send again. Addresses never go to disk or logs (the reply address is looked up
  from intake_senders.json by index at send time).
"""
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
CONFIG = PROJECT_DIR / "config/video-intake.json"   # presence enables the route on this host
SENDERS = PROJECT_DIR / "config/intake_senders.json"
CREDS = PROJECT_DIR / "config/credentials.json"
RUNS = PROJECT_DIR / "logs/video_jobs"
PAGE = "http://192.168.100.11:8765"                 # ltx25_web.py, cumulus2's end of the link
SIZE = "1280x704"
MAX_ATTACH = 20 * 1024 * 1024
MAX_PER_DAY = 10
WAIT_HOURS = 26                                      # a "wait for the window" clip can sit until 01:30
# Buddy, 2026-12-07: "VIDEO" alone should be enough; the colon is optional ("Videos ..." is not a request).
SUBJECT_RE = re.compile(r"^\s*video\b\s*:?\s*(.*)$", re.I | re.S)
TIME_RE = re.compile(r"(?:^|\s)(?:--?time|-t)\s+(\d{1,4})s?(?=[\s.,;!?)]|$)", re.I)  # Buddy's create_video option
REPLY_RE = re.compile(r"^\s*(?:re\s*:\s*)+(video\b.*)$", re.I | re.S)  # a reply to a clip = a change
RUN_RE = re.compile(r"\bv-\d{8}-\d{6}-[0-9a-f]{6}\b")
HTML_RE = re.compile(r"<(?:!doctype|html|head|body)\b", re.I)  # intake appends the HTML alternative  # "Request v-..." in the quoted result email
MAX_SECONDS = 60                                     # the page's limit
SILENT_RMS = 0.005                                   # below this the sound check calls the soundtrack silent
ADDR_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
WHISPER = Path.home() / ".cache/whisper/large-v3-turbo.pt"
BUSY_ET = (14 * 60 + 20, 15 * 60)                    # holdings run on this box (local_stt_mt.py)


class DailyCap(Exception):
    pass


def hide(text):
    return ADDR_RE.sub("<address>", str(text))


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {hide(msg)}", flush=True)


# ── intake side ──────────────────────────────────────────────────────────────

def route(rec, subject, body):
    """Mark Buddy's own VIDEO: request. Requester comes from the allowlist, never the body."""
    if not CONFIG.exists() or rec.get("requester", "").lower() != "buddy":
        return False
    if rec.get("status") == "refused" or rec.get("kind") in ("resend", "confirmation"):
        return False
    change = not SUBJECT_RE.match(subject or "") and earlier_run(subject, body)
    if not SUBJECT_RE.match(subject or "") and not change:
        return False
    rec.update(kind="video", tier=0, tier_name="Tier 0 (auto)",
               tier_reason=("Owner reply to a VIDEO email; re-rendered as a change of the earlier clip."
                            if change else "Owner VIDEO: request; rendered on cumulus2 and replied with the clip."),
               privacy="LOCAL_ONLY")
    if "dev_spec" in rec:
        rec["dev_spec"].update(tier=0, tier_name=rec["tier_name"], tier_reason=rec["tier_reason"])
    return True


def prompt_of(subject, body):
    """The subject's description is the prompt; the body is used only when the subject is just
    "VIDEO" (Buddy, 2026-12-07: "let the subject win over the body" -- his first no-colon
    request picked up five unrelated words from the body). Intake may hand the body over
    collapsed to one line."""
    m = SUBJECT_RE.match(subject or "")
    text = TIME_RE.sub(" ", m.group(1)).strip() if m else ""
    if not text:
        text = (body or "").replace("\r", "")
        # S718: intake hands over every body alternative, plain text then the raw HTML copy. The HTML's
        # quoted attributes ("message body", "text/html; charset=utf-8") became lines the clip had to
        # speak, and Buddy's 30-second trailer request was never made. Keep the plain text; an
        # HTML-only email keeps only its visible text.
        cut = HTML_RE.search(text)
        if cut and text[:cut.start()].strip():
            text = text[:cut.start()]
        elif cut:
            text = re.sub(r"<(head|style|script)\b.*?</\1\s*>", " ", text, flags=re.I | re.S)
            text = re.sub(r"<br\s*/?>|</(?:p|div)\s*>", "\n", text, flags=re.I)
            text = html.unescape(re.sub(r"<[^>]+>", " ", text)).replace("\xa0", " ")
            text = "\n".join(" ".join(l.split()) for l in text.split("\n"))
        text = re.split(r"(?:^|\s)(?:--\s|Sent from my |Get Outlook for |On [^\n]{4,80} wrote:)", text, maxsplit=1)[0]
        text = "\n".join(l for l in text.split("\n") if not l.lstrip().startswith(">")).strip()
    return text[:3000]


def seconds_of(subject):
    """(seconds to render, seconds asked or None). Buddy, 2026-12-07: a 15-second trailer by email."""
    m = TIME_RE.search(subject or "")
    if not m:
        return 5, None
    asked = int(m.group(1))
    return min(max(asked, 1), MAX_SECONDS), asked


def minutes_for(secs):
    """Rough minutes from email to clip on a free cumulus2: measured 3 for 5 s, 9 for 15 s, 38 for 60 s."""
    return max(3, round(secs * 0.62))


def _same_subject(subject):
    return " ".join(TIME_RE.sub(" ", subject or "").split()).lower()


def earlier_run(subject, body):
    """The finished clip a "Re: VIDEO" reply answers, as (run_id, meta), or None: the request id
    quoted from the result email, else the newest finished run with the same subject (-time aside)."""
    m = REPLY_RE.match(subject or "")
    if not m or not RUNS.is_dir():
        return None

    def finished(rid):
        try:
            meta = json.loads((RUNS / rid / "meta.json").read_text())
            done = json.loads((RUNS / rid / "result.json").read_text()).get("state") == "done"
        except (OSError, ValueError):
            return None
        return meta if done and meta.get("page_id") else None

    for rid in RUN_RE.findall(body or ""):
        if finished(rid):
            return rid, finished(rid)
    want = _same_subject(m.group(1))
    for d in sorted(RUNS.glob("v-*"), reverse=True):
        meta = finished(d.name)
        if meta and _same_subject(meta.get("subject")) == want:
            return d.name, meta
    return None


def change_text(body):
    """Buddy's own words in a reply: above the quoted result email ("Hi Buddy," / an Outlook header)."""
    text = prompt_of("VIDEO", body)
    return re.split(r"(?:^|\s)(?:From:\s|Hi Buddy,)", text, maxsplit=1)[0].strip()


def _buddy_emails():
    raw = json.loads(SENDERS.read_text())
    entry = next((v for k, v in raw.items() if k.lower() == "buddy" and isinstance(v, dict)), {})
    return [str(e).strip().lower() for e in entry.get("emails", [])]


def load_now():
    """cumulus2's load as its page sees it, for the first reply (Buddy, 2026-11-18: say whether the
    clip runs now or is delayed by other work). {} when the page does not answer."""
    try:
        got = page("GET", "/api/load", timeout=8)
        return {"free": bool(got.get("free")), "reason": str(got.get("reason") or "")[:200],
                "queued": int(got.get("queued") or 0)}
    except Exception:
        return {}


def start_job(rec, subject, body, popen=None, now=None):
    """One job per original Message-ID; returns the run id and sets rec["video_load"]. Raises DailyCap."""
    import fcntl
    mid = rec.get("message_id") or ""
    if not mid:
        raise ValueError("Message-ID required")
    found = None if SUBJECT_RE.match(subject or "") else earlier_run(subject, body)
    extra = {}
    if found:  # a change: Buddy's new words; -time from them, else the reply subject, else the old clip's
        text = change_text(body)
        secs, asked = seconds_of(next((s for s in (text, subject, found[1]["subject"])
                                       if TIME_RE.search(s or "")), ""))
        prompt = " ".join(TIME_RE.sub(" ", text).split())[:3000]
        extra = {"from_run": found[0], "from_page": found[1]["page_id"], "seconds": secs, "asked": asked}
        rec["video_change_of"] = found[0]
    else:
        prompt = prompt_of(subject, body)
        secs = seconds_of(subject)[0]
    if not prompt:
        raise ValueError("empty video description")
    rec["video_seconds"] = secs
    idx = _buddy_emails().index((rec.get("from_email") or "").strip().lower())  # ValueError if not Buddy's
    RUNS.mkdir(parents=True, exist_ok=True)
    with (RUNS / ".launch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for meta in RUNS.glob("v-*/meta.json"):
            if json.loads(meta.read_text()).get("message_id") == mid:
                return meta.parent.name
        now = now or datetime.now()
        if len(list(RUNS.glob(f"v-{now:%Y%m%d}-*"))) >= MAX_PER_DAY:
            raise DailyCap(f"already {MAX_PER_DAY} video requests today")
        run_id = f"v-{now:%Y%m%d-%H%M%S}-{hashlib.sha256(mid.encode()).hexdigest()[:6]}"
        d = RUNS / run_id
        d.mkdir()
        (d / "prompt.txt").write_text(prompt + "\n")
        (d / "meta.json").write_text(json.dumps({
            "message_id": mid, "subject": subject, "reply_to_index": idx,
            "requested": now.isoformat(timespec="seconds"), **extra}, indent=1))
        rec["video_load"] = load_now()  # before the launch, so our own clip is not counted as ahead
        _launch(run_id, popen)
        return run_id


MAX_LAUNCHES = 5


def _launch(run_id, popen=None):
    d = RUNS / run_id
    meta = json.loads((d / "meta.json").read_text())
    meta["launches"] = meta.get("launches", 0) + 1
    (d / "meta.json").write_text(json.dumps(meta, indent=1))
    with open(d / "worker.log", "a") as out:
        p = (popen or subprocess.Popen)(
            [sys.executable, "-u", str(PROJECT_DIR / "video_intake.py"), "worker", run_id],
            cwd=str(PROJECT_DIR), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True)
    (d / "worker.pid").write_text(str(getattr(p, "pid", 0)))


def _alive(pid):
    try:
        os.kill(pid, 0)
        return pid > 0
    except (OSError, ValueError):
        return False


KEEP_DAYS = 7


def prune(now=None):
    """Buddy, 2026-11-18: clips go after 7 days. This box keeps a copy of each emailed clip; its
    mp4 is removed 7 days after the reply (result.json's time). The job's records stay."""
    now, gone = now or time.time(), []
    for res in RUNS.glob("v-*/result.json") if RUNS.exists() else []:
        if now - res.stat().st_mtime > KEEP_DAYS * 86400:
            for clip in list(res.parent.glob("*.mp4")) + list(res.parent.glob("*.part")):
                clip.unlink()
                gone.append(f"{res.parent.name}/{clip.name}")
    return gone


def resume(popen=None, alive=_alive):
    """Each intake pass: restart a job whose worker died (an intake restart kills it)
    before it finished. The worker carries on from its saved page id; a job that
    already wrote result.json is never touched, so nothing is sent twice."""
    restarted = []
    for gone in prune():
        log(f"{gone}: removed, 7 days after the reply")
    for d in sorted(RUNS.glob("v-*")) if RUNS.exists() else []:
        if (d / "result.json").exists() or not (d / "meta.json").exists():
            continue
        pid = (d / "worker.pid").read_text().strip() if (d / "worker.pid").exists() else "0"
        if alive(int(pid or 0)):
            continue
        meta = json.loads((d / "meta.json").read_text())
        if meta.get("launches", 0) >= MAX_LAUNCHES:
            (d / "result.json").write_text(json.dumps({
                "state": "gave_up", "sent": False,
                "detail": f"the worker stopped {MAX_LAUNCHES} times; no reply was sent"}, indent=1))
            log(f"{d.name}: gave up after {MAX_LAUNCHES} launches; no reply sent")
            continue
        _launch(d.name, popen)
        restarted.append(d.name)
        log(f"{d.name}: worker was not running; restarted it")
    return restarted


# ── worker side ──────────────────────────────────────────────────────────────

def page(method, path, body=None, timeout=30):
    req = urllib.request.Request(PAGE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"} if body is not None else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def download(page_id, dest, expect):
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(f"{PAGE}/clip/{page_id}.mp4", timeout=120) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    if tmp.stat().st_size != expect or expect <= 0:
        raise ValueError(f"download size {tmp.stat().st_size} != {expect}")
    tmp.rename(dest)


def whisper_check(mp4):
    """(spoken lines, audio RMS) with the box's own Whisper; waits out the holdings run."""
    while True:
        t = datetime.now()
        if not BUSY_ET[0] <= t.hour * 60 + t.minute < BUSY_ET[1]:
            break
        time.sleep(60)
    import numpy as np
    import whisper
    audio = whisper.load_audio(str(mp4))
    rms = float(np.sqrt(np.mean(np.square(audio)))) if audio.size else 0.0
    result = whisper.load_model(str(WHISPER)).transcribe(audio)
    return [s["text"].strip() for s in result["segments"] if s["text"].strip()], rms


def words(s):
    return re.findall(r"[a-z0-9']+", s.lower())


def sound_check(mp4, prompt, transcribe=None):
    want = [q.strip() for q in re.findall(r'["“]([^"”]{2,400})["”]', prompt)]
    try:
        lines, rms = (transcribe or whisper_check)(mp4)
    except Exception as e:
        return {"ran": False, "why": type(e).__name__, "want": want}
    heard = " ".join(lines).strip()
    res = {"ran": True, "heard": heard, "want": want, "rms": round(rms, 4)}
    if want:
        exp, got = words(" ".join(want)), set(words(heard))
        res["recall"] = round(sum(w in got for w in exp) / max(len(exp), 1), 2)
        res["match"] = res["recall"] >= 0.8
        # S717: a 15 s trailer said its one line two and a half times and the check still said
        # "They match" (Buddy heard it: "you repeated the same thing twice"). Count the starts.
        res["starts"] = max((starts(words(heard), words(w)[:4]) for w in want if words(w)), default=0)
    return res


def starts(seq, run):
    """How many times `run` (a line's first words) begins in `seq`, without overlaps."""
    n, i = 0, 0
    while run and i + len(run) <= len(seq):
        if seq[i:i + len(run)] == run:
            n, i = n + 1, i + len(run)
        else:
            i += 1
    return n


def sound_lines(s):
    if not s.get("ran"):
        return ["- Sound was not checked: the check could not run on CUMULUS. "
                "Please watch it before sharing."]
    out = []
    bare = lambda t: t.strip().rstrip(".!?,;: ")
    if s["want"]:
        asked = " / ".join(f'"{bare(w)}"' for w in s["want"])
        heard = f'"{bare(s["heard"])}"' if s["heard"] else "no speech"
        verdict = ("They match." if s["match"]
                   else "They do not match, so watch it before using it.")
        out.append(f"- Spoken words: you asked for {asked}, and the transcript heard {heard}. {verdict}")
        if s.get("starts", 0) > 1:
            out.append(f"- The line is spoken {s['starts']} times, not once: long clips tend to repeat "
                       "a line to fill the time.")
    elif s["heard"]:
        out.append(f'- You did not ask for spoken words, but the transcript heard "{bare(s["heard"])}". '
                   "(Whisper sometimes hears words in music or noise.)")
    else:
        out.append("- You did not ask for spoken words, and none were heard.")
    out.append("- The soundtrack is silent." if s["rms"] < SILENT_RMS else "- The clip has sound.")
    out.append("- Lip sync, and whether each sound fits what is on screen, were not checked "
               "by machine. Please watch it before sharing.")
    return out


def reply_body(box, prompt, st, mp4_bytes, attached, link, sound, wall, run_id, waited=0, secs=5, asked=None,
               change_of=None):
    shown = prompt if len(prompt) <= 300 else prompt[:297] + "..."
    what = f"your change to the clip from request {change_of}" if change_of else "your video"
    head = f"Hi Buddy,\n\n"
    if st["state"] != "done":
        why = ("cumulus2's memory guard refused to start it, to protect the other models on "
               "the box" if st["state"] == "refused" else "the render did not finish")
        return (head + f"{what[0].upper() + what[1:]} could not be made this time:\n\n    {shown}\n\n"
                f"Reason: {why} ({st.get('detail') or st['state']}).\n"
                "Please send it again later, or use the video page.\n\n"
                f"Request {run_id}.\n\n— {box}")
    mb = f"{mp4_bytes / 1048576:.1f} MB"
    capped = (f" You asked for {asked} seconds; the page makes 1 to {MAX_SECONDS}."
              if asked is not None and asked != secs else "")
    # S717: a clip the sound check found silent was still called "with sound" (seen on a live test).
    silent = sound.get("ran") and sound.get("rms", 1) < SILENT_RMS
    length = f"{secs} seconds, no audible sound" if silent else f"{secs} seconds with sound"
    if attached:
        where = f"It is attached: {st['width']}x{st['height']}, {length}, {mb}.{capped}"
    else:
        where = (f"It is {secs} seconds and {mb}, too big to attach.{capped} Download it here:\n{link}\n"
                 "That page is private: it opens only for you, after you sign in. "
                 "The clip stays there for 7 days.")
    n = st.get("shots") or 1
    if n > 1:  # S718: a clip longer than 5 s is made as shots of up to 5 s, so a line is not repeated
        where += (f"\nIt was made as {n} shots of about {secs / n:g} seconds, joined in order, with each quoted "
                  "line in one shot so it is spoken once. Each shot is drawn on its own, so faces and voices "
                  "can change a little between shots.")
    took = ""
    if wall:
        took = f"It took {wall // 60} min {wall % 60} s from your email to the finished clip"
        took += (f", {waited // 60} min of it waiting for cumulus2 to be free of other work."
                 if waited >= 120 else ".")
    return (head + f"Here is {what} from cumulus2:\n\n    {shown}\n\n{where}\n{took}\n\n"
            "Sound check (by machine, on CUMULUS):\n" + "\n".join(sound_lines(sound)) + "\n\n"
            "It is AI-generated. If you share it, label it as AI-generated (LTX-2 Community "
            "License), and never use it to imitate a real person.\n\n"
            f"Request {run_id}.\n\n— {box}")


def sent_mail_check(creds, run_id, since, tries=6):
    """The reply in this box's actual Sent Mail, found by its request id. None if not seen."""
    import imaplib
    import intake
    from runtime_config import load_sources
    account = intake.find_account(load_sources(intake.CONFIG_PATH))
    for _ in range(tries):
        with imaplib.IMAP4_SSL(account["imap_server"], account.get("imap_port", 993), timeout=20) as m:
            m.login(account["address"], creds[account["credential_key"]])
            if m.select('"[Gmail]/Sent Mail"', readonly=True)[0] == "OK":
                ok, ids = m.uid("search", None, "SINCE", since.strftime("%d-%b-%Y"),
                                "X-GM-RAW", f'"{run_id}"')
                uids = ids[0].split() if ok == "OK" and ids and ids[0] else []
                if len(uids) == 1:
                    return {"uid": uids[0].decode(), "checked": datetime.now().isoformat(timespec="seconds")}
        time.sleep(10)
    return None


def worker(run_id, http=page, fetch=download, send=None, transcribe=None, verify=None,
           lifecycle=None, sleep=time.sleep, clock=time.time, creds=None, emails=None):
    d = RUNS / run_id
    meta = json.loads((d / "meta.json").read_text())
    if (d / "result.json").exists():
        log(f"{run_id}: already finished; nothing to do")
        return json.loads((d / "result.json").read_text())
    prompt = (d / "prompt.txt").read_text().strip()
    started = datetime.fromisoformat(meta["requested"])
    secs, asked = (meta["seconds"], meta.get("asked")) if "seconds" in meta else seconds_of(meta["subject"])
    if not meta.get("page_id"):
        meta["page_id"] = http("POST", "/api/submit", {"prompt": prompt, "size": SIZE, "mode": "now",
                                                       "seconds": secs,
                                                       **({"from": meta["from_page"]} if meta.get("from_page")
                                                          else {})})["id"]
        (d / "meta.json").write_text(json.dumps(meta, indent=1))
        log(f"{run_id}: submitted to cumulus2 as {meta['page_id']}")
    deadline, misses, ran_at = clock() + WAIT_HOURS * 3600, 0, None
    while True:
        try:
            st = http("GET", f"/api/job/{meta['page_id']}")
            misses = 0
        except (urllib.error.URLError, OSError, ValueError) as e:
            misses += 1
            st = {"state": "unreachable", "detail": type(e).__name__}
            if misses >= 30:
                st = {"state": "failed", "detail": "cumulus2's page stopped answering"}
                break
        if st["state"] == "running" and not ran_at:
            ran_at = datetime.now()
        if st["state"] in ("done", "refused", "failed", "interrupted"):
            break
        if clock() > deadline:
            st = {"state": "failed", "detail": f"no result after {WAIT_HOURS} hours"}
            break
        sleep(20)
    log(f"{run_id}: page state {st['state']}")
    mp4, attached, sound, link, size = d / f"ltx25-{meta.get('page_id')}-AI-generated.mp4", False, {}, "", 0
    if st["state"] == "done":
        try:
            fetch(meta["page_id"], mp4, st["bytes"])
            size = mp4.stat().st_size
            attached = size <= MAX_ATTACH
            sound = sound_check(mp4, prompt, transcribe)
            log(f"{run_id}: {size} bytes; sound check ran={sound.get('ran')} match={sound.get('match')}")
        except Exception as e:
            st = {"state": "failed", "detail": f"could not fetch the clip ({type(e).__name__})"}
    if st["state"] == "done" and not attached:
        cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
        link = f"{cfg.get('link_base', 'http://cumulus2:8765').rstrip('/')}/clip/{meta['page_id']}.mp4"
    creds = creds if creds is not None else json.loads(CREDS.read_text())
    emails = emails if emails is not None else _buddy_emails()
    to = emails[meta["reply_to_index"]]
    import mailer
    from_email = creds.get("outlook_email", "")
    box = mailer.sender_name(from_email, creds)
    wall = int((datetime.now() - started).total_seconds()) if st["state"] == "done" else 0
    waited = int((ran_at - started).total_seconds()) if ran_at and wall else 0
    body = reply_body(box, prompt, st, size, attached, link, sound, wall, run_id, waited, secs, asked,
                      meta.get("from_run"))
    subject = meta["subject"]
    subject = subject if subject.lower().startswith("re:") else "Re: " + subject
    result = {"state": st["state"], "detail": st.get("detail", ""), "bytes": size,
              "attached": attached, "linked": bool(link), "sound": {k: v for k, v in sound.items()
                                                                 if k not in ("heard", "want")},
              "sent": None, "finished": datetime.now().isoformat(timespec="seconds")}
    (d / "result.json").write_text(json.dumps(dict(result, sent="pending"), indent=1))  # never twice
    ok = (send or mailer.send)(from_email, creds.get("outlook_password", ""), to, subject, body,
                               attachments=[str(mp4)] if attached else None, creds=creds,
                               on_error="false", log=log, watch_promises=False, auto_submitted=True)
    result["sent"] = bool(ok)
    if ok:
        try:
            result["sent_mail"] = (verify or sent_mail_check)(creds, run_id, started - timedelta(days=1))
        except Exception as e:
            result["sent_mail"] = None
            result["sent_mail_error"] = type(e).__name__
    (d / "result.json").write_text(json.dumps(result, indent=1))
    log(f"{run_id}: reply sent={result['sent']} sent_mail={'seen' if result.get('sent_mail') else 'not seen'}")
    try:
        import intake_lifecycle
        row = (None, to, subject, None, meta["message_id"])
        if ok and result.get("sent_mail"):
            (lifecycle or intake_lifecycle.update)(PROJECT_DIR, row, "sent_verified", "delivery-review",
                "video reply seen in actual Sent Mail",
                {"video_run": run_id, "sent_receipt": f"Sent Mail uid {result['sent_mail']['uid']}"})
        else:
            (lifecycle or intake_lifecycle.update)(PROJECT_DIR, row,
                "sent_unverified" if ok else "blocked_on_evidence", "cowork",
                "check the video reply in Sent Mail" if ok else "video reply failed to send; see result.json",
                {"video_run": run_id})
    except Exception as e:
        log(f"{run_id}: lifecycle update failed ({type(e).__name__}); the reply is unaffected")
    return result


# ── selftest (offline: temp dir, fake page/mail/whisper, no network, no live files) ──

def selftest():
    import tempfile
    global RUNS, CONFIG, SENDERS
    checks = []

    def ok(name, cond):
        checks.append((name, bool(cond)))

    global load_now
    saved = RUNS, CONFIG, SENDERS, load_now
    load_now = lambda: {"free": False, "reason": "another video is rendering", "queued": 1}  # never the live page
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        RUNS, CONFIG, SENDERS = tmp / "runs", tmp / "video-intake.json", tmp / "senders.json"
        SENDERS.write_text(json.dumps({"Buddy": {"emails": ["owner@example.test"]},
                                       "bill": {"emails": ["client@example.test"]}}))
        rec = lambda who="buddy", **k: dict({"requester": who, "status": "queued", "kind": "build",
                                             "message_id": "<m1@x>", "from_email": "owner@example.test",
                                             "dev_spec": {}}, **k)
        r = rec()
        ok("route is off on a host without the config", not route(r, "VIDEO: a dog", "") and r["kind"] == "build")
        CONFIG.write_text("{}")
        ok("Buddy's VIDEO: subject routes to video", route(r, "VIDEO: a dog", "") and r["kind"] == "video")
        ok("a client's VIDEO: subject does not", not route(rec("bill"), "VIDEO: a dog", ""))
        ok("a reply with no finished clip does not", not route(rec(), "Re: VIDEO: a dog", ""))
        ok("a held request stays held", not route(rec(status="refused"), "VIDEO: x", ""))
        ok("a plain subject does not", not route(rec(), "Make me a video", ""))
        r = rec()
        ok("VIDEO without a colon routes too (Buddy, 12-07)",
           route(r, "VIDEO create a trailer -time 15", "") and r["kind"] == "video")
        ok("'Videos ...' is not a request", not route(rec(), "Videos from the trip", ""))
        ok("a no-colon subject gives the same prompt", prompt_of("VIDEO a red kite -time 20", "") == "a red kite")
        ok("a bare VIDEO subject uses the body, signature cut",
           prompt_of("VIDEO", "A cat on a sofa. Sent from my iPhone") == "A cat on a sofa."
           and prompt_of("VIDEO: -time 10", "A cat on a sofa.") == "A cat on a sofa.")
        ok("the subject's description wins over the body (Buddy, 12-07)",
           prompt_of("VIDEO a red kite -time 15", "Five unrelated words here.") == "a red kite")
        ok("an empty body uses the subject", prompt_of("VIDEO: a red kite", "  ") == "a red kite")
        mime = ('A cat says "Hello there." on a sofa.\n\n<html aria-label="message body">\n<head>\n'
                '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">\n</head>\n'
                '<body style="overflow-wrap: break-word;"><font size="4">A cat says "Hello there." on a sofa.'
                '</font></body></html>')
        ok("the HTML copy of the body never joins the prompt (S718, 12-07)",
           prompt_of("VIDEO -time 30", mime) == 'A cat says "Hello there." on a sofa.')
        ok("an HTML-only body keeps only its visible text",
           prompt_of("VIDEO", mime[mime.index("<html"):]) == 'A cat says "Hello there." on a sofa.')
        launched = []
        fake_popen = lambda args, **k: launched.append(args)
        run_id = start_job(r, "VIDEO: a dog", "A dog barks twice.", popen=fake_popen)
        again = start_job(r, "VIDEO: a dog", "A dog barks twice.", popen=fake_popen)
        ok("one job per Message-ID", run_id == again and len(launched) == 1)
        meta = json.loads((RUNS / run_id / "meta.json").read_text())
        ok("no address is written to disk (only its index)",
           "owner@example.test" not in (RUNS / run_id / "meta.json").read_text()
           and meta["reply_to_index"] == 0)
        try:
            start_job(rec(message_id="<m2@x>", from_email="client@example.test"), "VIDEO: x", "y", popen=fake_popen)
            ok("a non-Buddy address cannot start a job", False)
        except ValueError:
            ok("a non-Buddy address cannot start a job", True)

        posted = []

        def fake_page(states):
            seq = iter(states)
            return lambda m, path, body=None: (posted.append(body) or {"id": "20261118-120000-abcd"}
                                               if m == "POST" else next(seq))

        sent, lifecycle = [], []

        def fake_send(*a, **k):
            sent.append((a, k))
            return True

        def fetch(pid, dest, expect):  # relative_to() raises if a path outside the temp dir ever arrives (T32)
            (tmp / Path(dest).relative_to(tmp)).write_bytes(b"x" * expect)

        done = {"state": "done", "detail": "clip: exit 0", "width": 1280, "height": 704, "bytes": 2048}
        res = worker(run_id, http=fake_page([{"state": "queued"}, {"state": "running"}, done]),
                     fetch=fetch, send=fake_send, sleep=lambda s: None,
                     transcribe=lambda p: (["Woof woof."], 0.2), verify=lambda *a: {"uid": "7"},
                     lifecycle=lambda *a: lifecycle.append(a), creds={"outlook_email": "box@cumulustask.com"},
                     emails=["owner@example.test"])
        (a, k) = sent[0]
        ok("the reply goes to Buddy's address only", a[2] == "owner@example.test" and not k.get("cc"))
        ok("the clip is attached under 20 MB", res["attached"] and k["attachments"][0].endswith(".mp4"))
        ok("the subject is a reply to his", a[3] == "Re: VIDEO: a dog")
        ok("no -time asks the page for 5 seconds, and the reply says so",
           posted and posted[0].get("seconds") == 5 and "5 seconds with sound" in a[4])
        ok("-time 15 in the subject gives 15 seconds", seconds_of("VIDEO: trailer -time 15") == (15, 15))
        ok("--time, -t and a trailing s work too", seconds_of("VIDEO: x --time 30s") == (30, 30)
           and seconds_of("VIDEO: -t 10 x") == (10, 10))
        ok("over 60 is capped at the page's limit", seconds_of("VIDEO: x -time 900") == (60, 900))
        ok("no -time is 5 seconds", seconds_of("VIDEO: a dog") == (5, None))
        ok("a number in the words is not a length", seconds_of("VIDEO: 15 dogs, time to play") == (5, None))
        ok("-time may end a sentence", seconds_of("Make it brighter -time 20.") == (20, 20))
        ok("-time is not part of a subject-only prompt", prompt_of("VIDEO: a red kite -time 20", "") == "a red kite")
        capped = reply_body("CUMULUS", "p", done, 2048, True, "", {}, 200, "v-x", secs=60, asked=900)
        ok("a capped length is explained", "60 seconds with sound" in capped and "You asked for 900" in capped)
        shot = reply_body("CUMULUS", "p", dict(done, shots=3), 2048, True, "", {}, 200, "v-x", secs=15)
        ok("a clip made of shots says so (S718)", "made as 3 shots of about 5 seconds" in shot
           and "shots" not in capped)
        quiet = reply_body("CUMULUS", "p", done, 2048, True, "",
                           {"ran": True, "rms": 0.0002, "want": [], "heard": ""}, 200, "v-x", secs=10)
        ok("a silent clip is not called 'with sound'",
           "10 seconds, no audible sound" in quiet and "with sound" not in quiet)
        ok("the reply is signed by the box, not Buddy", a[4].rstrip().endswith("— CUMULUS"))
        ok("the reply says lip sync was not checked", "were not checked by machine" in a[4])
        ok("the reply carries the AI-generated reminder", "AI-generated" in a[4])
        ok("auto-submitted, no promise tracking",
           k.get("auto_submitted") is True and k.get("watch_promises") is False)
        ok("Sent Mail proof marks the request sent_verified",
           lifecycle and lifecycle[0][2] == "sent_verified")
        ok("a finished job never sends twice",
           worker(run_id, http=None, send=fake_send) and len(sent) == 1)

        # S717: Buddy's reply to a clip ("30 seconds ... brighter") went to the answer route. A reply
        # to a finished clip is now a change of it, through the page's "Change this one" (from=).
        apple = f"Make it brighter.\n\nOn Dec 7, 2026, at 12:55 PM, CUMULUS wrote:\n> Hi Buddy,\n> Request {run_id}."
        outlook = f"Make it brighter. From: CUMULUS Sent: Monday To: Buddy Hi Buddy, Request {run_id}."
        ok("a reply quoting a finished request is a change of it",
           (earlier_run("Re: VIDEO: other words", apple) or [0])[0] == run_id)
        ok("without the request id, the same subject finds it (-time aside)",
           (earlier_run("RE: Re: VIDEO: a dog -time 30", "Make it brighter.") or [0])[0] == run_id)
        ok("a reply to no finished clip is not a change", earlier_run("Re: VIDEO: a cat", "brighter") is None)
        ok("a fresh VIDEO subject is never a change", earlier_run("VIDEO: a dog", apple) is None)
        ok("only Buddy's new words are the change (Apple and Outlook quoting)",
           change_text(apple) == "Make it brighter." and change_text(outlook) == "Make it brighter.")
        rc = rec(message_id="<c1@x>")
        ok("the reply routes to video", route(rc, "Re: VIDEO: a dog -time 30", apple) and rc["kind"] == "video")
        ch = start_job(rc, "Re: VIDEO: a dog -time 30", apple.replace("brighter.", "brighter -time 20."),
                       popen=fake_popen)
        cm = json.loads((RUNS / ch / "meta.json").read_text())
        ok("the change keeps the earlier clip and only the new words",
           cm.get("from_run") == run_id and cm.get("from_page") == "20261118-120000-abcd"
           and (RUNS / ch / "prompt.txt").read_text().strip() == "Make it brighter ."
           and rc.get("video_change_of") == run_id)
        ok("-time in the new words wins", cm.get("seconds") == 20 and rc["video_seconds"] == 20)
        extra_runs = []
        for n, (subj, want) in enumerate((("Re: VIDEO: a dog -time 30", 30), ("Re: VIDEO: a dog", 5))):
            extra_runs.append(start_job(rec(message_id=f"<c{n + 2}@x>"), subj, apple, popen=fake_popen))
            ok(f"else the reply subject's -time, else the old clip's ({want} s)",
               json.loads((RUNS / extra_runs[-1] / "meta.json").read_text()).get("seconds") == want)
        for x in extra_runs:  # not left for resume() to restart
            for f in (RUNS / x).iterdir():
                f.unlink()
            (RUNS / x).rmdir()
        sent.clear()
        posted.clear()
        worker(ch, http=fake_page([done]), fetch=fetch, send=fake_send, sleep=lambda s: None,
               transcribe=lambda p: ([], 0.2), verify=lambda *a: {"uid": "8"}, lifecycle=lambda *a: None,
               creds={"outlook_email": "box@cumulustask.com"}, emails=["owner@example.test"])
        ok("the page gets the earlier clip as 'from' and the new length",
           posted[0].get("from") == "20261118-120000-abcd" and posted[0].get("seconds") == 20)
        ok("the reply says it is a change", f"your change to the clip from request {run_id}" in sent[0][0][4]
           and "20 seconds" in sent[0][0][4])
        ok("the first reply's estimate follows the length",
           (minutes_for(5), minutes_for(15), minutes_for(60)) == (3, 9, 37))

        s = sound_check(Path("x"), 'A man says "the plows came through at six"',
                        transcribe=lambda p: (["The plows came through at six."], 0.1))
        ok("quoted words that were spoken match", s["match"])
        s = sound_check(Path("x"), 'A man says "the plows came through at six"',
                        transcribe=lambda p: (["Hello there."], 0.1))
        ok("quoted words that were not spoken do not match", s["match"] is False
           and any("do not match" in l for l in sound_lines(s)))
        rep = sound_check(Path("x"), 'A narrator says: "They were built to clean a river. Swarm of One."',
                          transcribe=lambda p: (["They were built to clean a river. Swarm of one. They were built "
                                                 "to clean a river. Swarm of one. They were built to"], 0.2))
        ok("a repeated line is counted and named (S717)", rep["match"] and rep["starts"] == 3
           and any("spoken 3 times, not once" in l for l in sound_lines(rep)))
        once = sound_check(Path("x"), 'He says "the plows came through"',
                           transcribe=lambda p: (["The plows came through."], 0.2))
        ok("a line said once is not called repeated", once["starts"] == 1
           and not any("times, not once" in l for l in sound_lines(once)))
        s = sound_check(Path("x"), "a dog", transcribe=lambda p: (_ for _ in ()).throw(RuntimeError()))
        ok("a sound check that fails says so plainly",
           not s["ran"] and "not checked" in sound_lines(s)[0])

        r2 = rec(message_id="<m3@x>")
        route(r2, "VIDEO: big", "")
        big = start_job(r2, "VIDEO: big", "A long river.", popen=fake_popen)
        CONFIG.write_text(json.dumps({"link_base": "https://video.example.test"}))
        sent.clear()
        res = worker(big, http=fake_page([dict(done, bytes=MAX_ATTACH + 1)]), fetch=fetch, send=fake_send,
                     sleep=lambda s: None, transcribe=lambda p: ([], 0.2), verify=lambda *a: None,
                     lifecycle=lambda *a: None, creds={"outlook_email": "box@cumulustask.com"},
                     emails=["owner@example.test"])
        a, k = sent[0]
        ok("over 20 MB it links instead of attaching",
           not k["attachments"] and "https://video.example.test/clip/20261118-120000-abcd.mp4" in a[4]
           and "private" in a[4])
        r3 = rec(message_id="<m4@x>")
        route(r3, "VIDEO: x", "")
        refused = start_job(r3, "VIDEO: x", "A boat.", popen=fake_popen)
        sent.clear()
        res = worker(refused, http=fake_page([{"state": "refused", "detail": "REFUSED clip: only 30 GiB"}]),
                     send=fake_send, sleep=lambda s: None, lifecycle=lambda *a: None,
                     creds={"outlook_email": "box@cumulustask.com"}, emails=["owner@example.test"])
        ok("a refused render gets a plain reply with the guard's reason",
           res["state"] == "refused" and "memory guard" in sent[0][0][4] and not sent[0][1]["attachments"])
        ok("hide() removes addresses from log lines", hide("to owner@example.test ok") == "to <address> ok")
        r5 = rec(message_id="<m5@x>")
        route(r5, "VIDEO: y", "")
        orphan = start_job(r5, "VIDEO: y", "A lighthouse.", popen=fake_popen)
        launched.clear()
        ok("resume leaves a live worker alone", resume(popen=fake_popen, alive=lambda p: True) == []
           and not launched)
        ok("resume restarts a dead worker, and only unfinished jobs",
           resume(popen=fake_popen, alive=lambda p: False) == [orphan] and len(launched) == 1)
        for _ in range(MAX_LAUNCHES):
            resume(popen=fake_popen, alive=lambda p: False)
        gave = json.loads((RUNS / orphan / "result.json").read_text())
        ok("resume gives up after MAX_LAUNCHES without sending", gave["state"] == "gave_up"
           and gave["sent"] is False)
        ok("start_job records cumulus2's load for the first reply",
           r.get("video_load", {}).get("reason") == "another video is rendering")
        old = tmp / "runs" / "v-20261101-000000-aaaaaa"
        old.mkdir(parents=True)
        (old / "result.json").write_text("{}")
        (old / "ltx25-x-AI-generated.mp4").write_bytes(b"x")
        os.utime(old / "result.json", (time.time() - 8 * 86400,) * 2)
        young = tmp / "runs" / "v-20261117-000000-bbbbbb"
        young.mkdir()
        (young / "result.json").write_text("{}")
        (young / "ltx25-y-AI-generated.mp4").write_bytes(b"x")
        gone = prune()
        ok("a clip 7 days after its reply is removed, its records kept",
           gone == ["v-20261101-000000-aaaaaa/ltx25-x-AI-generated.mp4"]
           and (old / "result.json").exists() and not (old / "ltx25-x-AI-generated.mp4").exists())
        ok("a younger clip stays", (young / "ltx25-y-AI-generated.mp4").exists())
        long_wait = reply_body("CUMULUS", "p", done, 2048, True, "", {}, 400, "v-x", waited=310)
        ok("a long wait is named in the reply", "5 min of it waiting for cumulus2" in long_wait)
        ok("a short wait is not", "waiting" not in reply_body("CUMULUS", "p", done, 2048, True, "", {}, 200,
                                                              "v-x", waited=40))
    RUNS, CONFIG, SENDERS, load_now = saved
    for name, good in checks:
        print(("PASS " if good else "FAIL ") + name)
    print(f"{sum(g for _, g in checks)}/{len(checks)} checks passed")
    return 0 if all(g for _, g in checks) else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["selftest"]:
        sys.exit(selftest())
    if len(sys.argv) == 3 and sys.argv[1] == "worker" and re.fullmatch(r"v-\d{8}-\d{6}-[0-9a-f]{6}", sys.argv[2]):
        worker(sys.argv[2])
        sys.exit(0)
    sys.exit("usage: video_intake.py selftest | worker v-YYYYmmdd-HHMMSS-xxxxxx")
