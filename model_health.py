#!/usr/bin/env python3
"""
model_health.py — daily API-model health check + self-heal (S56).
===============================================================================
Runs ON a box (CIRRUS/CUMULUS). For every KEYED API provider it live-tests the
currently-configured model with a tiny call. If a model has been retired /
deprecated ("no longer available", 404, model_not_found, ...), it AUTOMATICALLY
picks a current same-tier replacement from the provider's live model list,
verifies the replacement with another tiny call, writes it into
credentials.json, and notifies via Telegram. No human intervention.

Safety:
  * Only swaps on a MODEL-AVAILABILITY error. Auth/network errors -> alert, NO
    change (so a transient outage never rewrites your config).
  * Always live-tests a candidate BEFORE committing it.
  * Stays in the same cheap/fast tier (haiku / mini / flash) via per-provider
    preference filters. Every change is Telegram-notified + logged.
  * --dry-run: report only, change nothing.

Providers covered: anthropic (claude_model), gemini (gemini_model),
openai (openai_model). Grok/DeepSeek/Kimi included if keyed (Kimi: S301).

Usage:
  python3 model_health.py            # check + self-heal + notify
  python3 model_health.py --dry-run  # report only
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import llm_providers as L   # noqa: E402
import node_info            # S232: was a second copy of the same TARGET_ENV
                             # lookup as intake.py's -- one copy diverging from
                             # its service config (cumulus-intake.service,
                             # fixed this session) already mislabelled a real
                             # client email as CIRRUS. This copy's own service
                             # happens to be configured correctly, but two
                             # copies of one fragile lookup is the landmine,
                             # not just the one that already went off.

CREDS_PATH = HERE / "config" / "credentials.json"
DRY = "--dry-run" in sys.argv

# Budget for the liveness probe. NOT 5 (S75): reasoning-first models spend the
# budget on reasoning before emitting any text, so DeepSeek V4 returns an EMPTY
# string at max_tokens=5 and answers "OK" from 20 up — measured on CIRRUS,
# 2026-08-24. A probe tighter than the smallest model's reasoning preamble
# reports a healthy provider as broken every single day.
# S91 (2026-09-01): 64 was itself too tight, one provider over. gemini-flash-latest
# is a THINKING model and draws thinking tokens from the same budget before it
# emits any text: measured on cumulus1 over 12 runs it spent 51-61 tokens
# thinking on this very prompt, so 5 of 12 probes came back with NO text and
# cirrus-modelhealth reported a healthy Gemini as broken every morning from
# 2026-08-31. Note the shape: not a clean break but a ~40% flaky one, which is
# why it read as intermittent rather than as a bad constant.
#
# 512 is ~8x the largest thinking preamble measured, and the probe is five calls
# a day in total, so headroom here costs effectively nothing while a too-tight
# budget costs a false alarm every single morning. If this ever needs raising a
# THIRD time, stop ratcheting and drop thinking from the probe instead.
PROBE_TOKENS = 512

# provider -> the credentials.json field holding its model
MODEL_FIELD = {
    "anthropic": "claude_model",
    "gemini":    "gemini_model",
    "openai":    "openai_model",
    "grok":      "grok_model",
    "deepseek":  "deepseek_model",
    "kimi":      "kimi_model",      # S301: keyed on both boxes since S159, never checked
}

MODEL_ERR = re.compile(
    r"(no longer available|not found|does not exist|deprecated|model_not_found|"
    r"not supported|invalid model|unknown model|404|decommission)", re.I)

# Billing / out-of-credits / quota-exhausted failures. These are NOT self-healable
# (you can't swap your way out of an unfunded account) — they need Buddy to add
# funds / confirm auto-refill, so they get their own distinct Telegram alert.
BILLING_ERR = re.compile(
    r"(insufficient[_ ]?(quota|balance|funds|credit)|no credits|credit balance|"
    r"out of (credits|balance)|billing|payment required|add (funds|credits)|"
    r"purchase|top ?up|402|quota exceeded|exceeded your current quota)", re.I)

TRANSIENT_RESET = re.compile(
    r"(connection reset by peer|remote end closed connection|connection aborted)", re.I)


def load():
    return json.loads(CREDS_PATH.read_text())


def _atomic_json(path, d):
    """Replace `path` atomically with a temp file in the SAME directory."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as o:
            json.dump(d, o, indent=2)
            o.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _age_bin():
    # launchd's PATH has /opt/homebrew/bin; a bare ssh on CIRRUS may not.
    for c in (shutil.which("age"), "/opt/homebrew/bin/age", "/usr/bin/age",
              "/usr/local/bin/age"):
        if c and os.path.exists(c):
            return c
    raise RuntimeError("age binary not found")


def _secrets_dir():
    """This box's own age keypair (S62): one of these exists per box."""
    for name in ("cirrus-secrets", "cumulus-secrets"):
        d = Path.home() / ".config" / name
        if (d / "age-identity.txt").exists():
            return d
    return None


def save_field(field, value, creds_path=None, secrets_dir=None):
    """Persist ONE credentials field so it SURVIVES. S300 (T95).

    config/credentials.json is a symlink into RAM, rebuilt from
    credentials.json.age (CUMULUS every 10s, CIRRUS at boot). This used to
    os.replace() onto the symlink: CUMULUS reverted the swap within 10s, and
    CIRRUS got a PLAINTEXT credentials.json on persistent disk until reboot.
    Now: the .age source of truth FIRST, then the RAM copy in place, symlink
    kept. Raises if the .age cannot be written -- a heal that would silently
    revert must not be reported as healed. A checkout with no .age file keeps
    the plain-file write. Paths are injectable for the selftest (T32).
    """
    creds_path = Path(creds_path or CREDS_PATH)
    age_path = creds_path.with_name(creds_path.name + ".age")
    if not age_path.exists():
        d = json.loads(creds_path.read_text())
        d[field] = value
        _atomic_json(creds_path, d)
        return
    sdir = Path(secrets_dir) if secrets_dir else _secrets_dir()
    if sdir is None:
        raise RuntimeError(f"{age_path.name} exists but no age keypair in "
                           "~/.config/{cirrus,cumulus}-secrets")
    age = _age_bin()
    recipient = (sdir / "age-recipient.txt").read_text().strip()
    out = subprocess.run([age, "-d", "-i", str(sdir / "age-identity.txt"),
                          str(age_path)], capture_output=True, check=True)
    d = json.loads(out.stdout)
    del out
    d[field] = value
    tmp_age = age_path.with_name(age_path.name + ".tmp")
    try:
        subprocess.run([age, "-e", "-r", recipient, "-o", str(tmp_age)],
                       input=(json.dumps(d, indent=2) + "\n").encode(),
                       capture_output=True, check=True)
        os.chmod(tmp_age, 0o600)
        os.replace(tmp_age, age_path)
    finally:
        if tmp_age.exists():
            tmp_age.unlink()
    # The RAM copy, written at the symlink's TARGET so the link survives and
    # the plaintext never leaves RAM. CUMULUS's loop would rebuild it from
    # .age within 10s anyway; CIRRUS's would not until reboot.
    _atomic_json(creds_path.resolve(), d)


def test_model(provider, creds, model):
    """Live probe forcing `model`; confirm one transport reset before alerting."""
    c = dict(creds)
    c[MODEL_FIELD[provider]] = model
    if provider == "anthropic":
        c["claude_dev_model"] = ""      # ensure claude_model is the one used
    for attempt in range(2):
        try:
            r = L.call(provider, "health check", "Reply with the single word OK.",
                       c, max_tokens=PROBE_TOKENS, retries=1)
            txt = (r or "").strip()
            if txt:
                return (True, "")
            # An empty reply is a real probe failure; another try cannot
            # distinguish it from a model that exhausted its output budget.
            return (False, f"empty response at max_tokens={PROBE_TOKENS} — the "
                           f"call succeeded but the model emitted no text")
        except Exception as e:
            err = str(e)
            if attempt == 0 and TRANSIENT_RESET.search(err):
                time.sleep(2)
                continue
            return (False, err)


# ── provider model-list fetchers (return ordered candidate model ids) ──────────
def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())


def candidates_anthropic(creds):
    try:
        d = _get("https://api.anthropic.com/v1/models",
                 {"x-api-key": creds["anthropic_api_key"],
                  "anthropic-version": "2023-06-01"})
        ids = [m["id"] for m in d.get("data", [])]
    except Exception:
        return []
    haiku = sorted([i for i in ids if "haiku" in i], reverse=True)
    sonnet = sorted([i for i in ids if "sonnet" in i], reverse=True)
    return haiku + sonnet


def candidates_openai(creds):
    try:
        d = _get("https://api.openai.com/v1/models",
                 {"Authorization": f"Bearer {creds['openai_api_key']}"})
        ids = [m["id"] for m in d.get("data", [])]
    except Exception:
        return []
    bad = ("embed", "whisper", "tts", "audio", "image", "dall", "realtime",
           "moderation", "vision", "search", "transcribe")
    chat = [i for i in ids if i.startswith(("gpt", "o1", "o3", "o4"))
            and not any(b in i for b in bad)]
    mini = sorted([i for i in chat if "mini" in i or "nano" in i], reverse=True)
    rest = sorted([i for i in chat if i not in mini], reverse=True)
    return mini + rest


def candidates_gemini(creds):
    try:
        d = _get("https://generativelanguage.googleapis.com/v1beta/models?key="
                 + creds["gemini_api_key"])
        ms = [m["name"].split("/")[-1] for m in d.get("models", [])
              if "generateContent" in m.get("supportedGenerationMethods", [])]
    except Exception:
        return []
    bad = ("image", "tts", "audio", "vision", "embedding", "lyria",
           "nano-banana", "deep-research", "computer-use", "robotics",
           "transcribe", "gemma")
    usable = [m for m in ms if not any(b in m for b in bad)]

    # S92 — TWO corrections, both of which this healer would otherwise have
    # made worse rather than better.
    #
    # 1. STAY IN THE CONFIGURED TIER. This used to consider FLASH models only,
    #    so a failing Pro model was "healed" by silently dropping to the budget
    #    tier. Buddy moved both boxes OFF Flash on 2026-09-01 precisely because
    #    its answers were unreliable in the client-facing council; a self-heal
    #    that quietly puts it back is undoing a human decision without saying so.
    #    If nothing in the same tier works, return NOTHING — model_health then
    #    reports "broken (needs you)", which is the honest outcome. An alert
    #    beats a silent downgrade.
    #
    # 2. PREFER A PINNED VERSION OVER A ROLLING ALIAS. This used to return
    #    `alias + specific`, aliases FIRST. That is how a heal lands on
    #    `gemini-flash-latest` — the exact rolling alias that rolled onto a
    #    thinking model and broke cirrus-modelhealth every morning from
    #    2026-08-31 (T55). A pinned name can be retired loudly; an alias
    #    changes underneath you silently. Aliases are kept as a LAST resort,
    #    because some key is better than none.
    cur = (creds.get("gemini_model") or "")
    want_flash = "flash" in cur
    tier = [m for m in usable if ("flash" in m) == want_flash]
    # A preview is acceptable only if that is already what we are running --
    # never promote a stable config onto a preview behind the operator's back.
    if "preview" not in cur:
        tier = [m for m in tier if "preview" not in m]
    alias = [m for m in tier if m.endswith("latest")]
    specific = sorted([m for m in tier if m not in alias], reverse=True)
    return specific + alias


def candidates_grok(creds):
    try:
        d = _get("https://api.x.ai/v1/models",
                 {"Authorization": f"Bearer {creds['grok_api_key']}"})
        ids = [m["id"] for m in d.get("data", [])]
    except Exception:
        return []
    bad = ("image", "vision", "embed", "audio", "tts")
    chat = [i for i in ids if "grok" in i and not any(b in i for b in bad)]
    mini = sorted([i for i in chat if "mini" in i or "fast" in i], reverse=True)
    rest = sorted([i for i in chat if i not in mini], reverse=True)
    return mini + rest


CANDIDATES = {
    "anthropic": candidates_anthropic,
    "gemini":    candidates_gemini,
    "openai":    candidates_openai,
    "grok":      candidates_grok,
    "deepseek":  lambda c: [],
    # S301: report, never auto-swap -- same call as deepseek. Kimi's lineup is
    # four ids (k2.6, k2.7-code(-highspeed), k3); picking one is a cost decision.
    "kimi":      lambda c: [],
}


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


def tg(msg, _creds=None, _open=None):
    """S576: Telegram's legacy Markdown answers 400 to one stray `_ * [`, and
    this used to swallow that, losing the whole alert (intake.py had the same
    bug, fixed S575). A 400 now retries as plain text. `_creds`/`_open` are
    selftest seams."""
    creds = _creds if _creds is not None else load()
    tok = creds.get("telegram_bot_token", "")
    uid = str(creds.get("telegram_user_id", "")).strip()
    if not tok or not uid or (DRY and _open is None):
        return
    if _hold(msg, tok):   # S685: Telewarden handles it first; it tells Buddy if it cannot
        return
    _open = _open or urllib.request.urlopen
    for mode in ("Markdown", None):
        fields = {"chat_id": uid, "text": msg}
        if mode:
            fields["parse_mode"] = mode
        try:
            _open(f"https://api.telegram.org/bot{tok}/sendMessage",
                  data=urllib.parse.urlencode(fields).encode(), timeout=15)
            return _outbox(msg, True, tok)
        except urllib.error.HTTPError as e:
            if e.code != 400:          # only a formatting rejection is worth a plain retry
                return _outbox(msg, False, tok)
        except Exception:
            return _outbox(msg, False, tok)
    _outbox(msg, False, tok)     # both modes refused


def node_name():
    return node_info.node_name()


# ── Local runtime drift (S91) ─────────────────────────────────────────────────
# Buddy, 2026-09-01: "is there any reason our agents running on Cirrus and Cumulus
# can test for this at least once or twice a week instead of us finding this now?"
#
# Fair hit. This file has watched the five PAID API providers daily since S56 and
# even self-heals a retired model — but nothing watched the LOCAL runtime. CIRRUS
# sat on ollama 0.24.0 while 0.33.2 shipped, and we only found out because a
# model refused to pull and blocked a benchmark. That is the same class of gap
# this file already exists to close, one layer down.
#
# Deliberately REPORT-ONLY. Upgrading a runtime that serves the 02:00 digest is
# not a self-heal: today's upgrade needed a symlink swap, a 650 MB tree, and a
# rollback when the first attempt broke generation. Detection is automatic;
# the upgrade stays a decision.
RUNTIME_STATE = HERE / "logs" / "runtime-drift.json"
OLLAMA_RELEASES = "https://api.github.com/repos/ollama/ollama/releases/latest"


def _installed_ollama():
    """Version of the ollama BINARY, not of whatever server happens to answer.

    `ollama --version` queries the running server, so it reports the SERVER's
    version regardless of which binary you hand it — that is exactly how S91's
    upgrade "verified" a new binary and printed the old version back. Pointing
    OLLAMA_HOST at a dead port makes it report the client's own version.
    """
    import subprocess
    for exe in ("/usr/local/bin/ollama", "/usr/bin/ollama", "ollama"):
        try:
            env = dict(os.environ, OLLAMA_HOST="127.0.0.1:1")
            r = subprocess.run([exe, "--version"], capture_output=True, text=True,
                               timeout=20, env=env)
            m = re.search(r"client version is ([0-9][0-9.]*)", r.stdout + r.stderr)
            if m:
                return m.group(1)
            m = re.search(r"version is ([0-9][0-9.]*)", r.stdout + r.stderr)
            if m:
                return m.group(1)
        except Exception:
            continue
    return ""


def _latest_ollama():
    try:
        req = urllib.request.Request(
            OLLAMA_RELEASES, headers={"User-Agent": "cirrus-modelhealth"})
        with urllib.request.urlopen(req, timeout=25) as r:
            return (json.loads(r.read().decode()).get("tag_name") or "").lstrip("v")
    except Exception:
        return ""


def _ver_tuple(v):
    out = []
    for part in (v or "").split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(0)
    return tuple(out + [0, 0, 0])[:3]


# S137. A cold load of a 17 GB model on the Mac takes longer than llm_providers'
# 120 s; this probe has its own budget so a slow load is not misread as broken.
LOCAL_LOAD_TIMEOUT = 180


def check_local_model_loads(creds):
    """(line, should_notify). Does the CONFIGURED local model actually LOAD and
    answer? One tiny completion against ollama_url with ollama_model, judged on
    the HTTP STATUS: a 200 means the runtime loaded the weights and generated;
    the text is irrelevant (so a thinking model's reasoning budget cannot make a
    healthy box read as broken). A 500 or a timeout means every local call on
    this box is going to the PAID model.

    Why this exists (S137, 2026-09-08): CIRRUS ran ollama 0.24.0 while
    qwen3.8:27b requires 0.32.12 ("unknown model architecture: qwen35"). The
    05:30 health run said "runtime: 0.24.0 is BEHIND", "models: 5 current" and
    five healthy cloud providers -- and every local call had returned HTTP 500
    since 2026-09-05, three days, unseen. /api/tags says a model EXISTS; the
    version check says the runtime is OLD; only a completion says it LOADS.
    Found because a promise-detection probe escalated to Haiku where ollama was
    expected. Notifies EVERY run it fails, unlike the once-per-release drift
    rule: drift is a decision, a model that will not load is an outage.
    Never raises."""
    url = (creds or {}).get("ollama_url")
    model = (creds or {}).get("ollama_model")
    if not url or not model:
        return ("local model: not configured on this box (no ollama_url / ollama_model)", False)
    body = json.dumps({"model": model, "max_tokens": 32,
                       "messages": [{"role": "user", "content": "Reply with the single word OK."}]}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = datetime.now()
    try:
        with urllib.request.urlopen(req, timeout=LOCAL_LOAD_TIMEOUT) as r:
            r.read()
        secs = (datetime.now() - t0).total_seconds()
        return (f"local model {model} LOADS and answers ({secs:.0f} s)", False)
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode(errors="replace")[:160]
        except Exception:
            detail = ""
        return (f"local model {model} FAILS TO LOAD: HTTP {e.code} {detail} "
                f"-- every local call on this box is going to the PAID model", True)
    except Exception as e:  # noqa: BLE001 -- timeout, refused, DNS: all mean "not serving"
        return (f"local model {model} FAILS TO LOAD: {type(e).__name__}: {str(e)[:120]} "
                f"-- every local call on this box is going to the PAID model", True)


# ── Local → paid fallback rate (S141, watcher audit item 1) ───────────────────
# THE CLASS THIS GUARDS: a job that still runs, still reports success, and has
# quietly stopped using the free local model -- every call going to a paid one.
# S137 is the case: CIRRUS's local model returned HTTP 500 for three days and
# every "local" call there was billed, behind three green checks.
#
# check_local_model_loads() (S137) answers "can the model load AT ALL". This
# answers the question it cannot: "is the WORK actually going there?" A model
# that loads but is bypassed -- wrong config, a fallback chain that never
# recovers, a timeout too tight -- looks identical to a healthy box until the
# bill arrives.
#
# Providers that are FREE and ours. Everything else is billed.
LOCAL_PROVIDERS = {"vllm", "ollama"}

# Tasks with a local-first path, and the most paid share each may show over 24h.
#
# ⚠ THESE THRESHOLDS ARE PROVISIONAL AND DELIBERATELY LOOSE (S141). Measured
# 2026-09-09 over 7 days: catalogue 3 paid / 49 = 6.1%, routing 11 / 52 = 21.2%.
# The values the S140 handoff proposed (10% and 25%) sit just ABOVE those, which
# means they would have stayed silent through the very defect found the same
# morning -- the halftime jobs escalating because a 4,000-token budget truncated
# the local model's reply (fixed, 44b31fe). A threshold set at the level the
# system is already running at blesses the status quo; it is a check that can
# only ever fire for a catastrophe.
#
# They are kept loose FOR NOW so this alert does not cry wolf in its first days
# (T9), and the real work is the ZERO_LOCAL rule below, which needs no tuning.
# RE-TIGHTEN from post-fix data once three clean runs exist -- worklisted.
LOCAL_FIRST_TASKS = {
    "halftime_catalogue":    0.10,
    "halftime_routing":      0.25,
    "intake:promise_detect": 0.10,
    "billsnow:draft":        0.0,
    # S707: Bill's HOA screen. Its local calls are logged as hoa-leads:screen-local
    # and its paid council as hoa-leads (aliased below). It fell back to the paid
    # council on 8 nights from 11-24 to 12-03 and nothing alerted.
    "hoa-leads":             0.0,
}

# Local calls logged under a different task name from the task's paid fallback.
LOCAL_FIRST_ALIASES = {"hoa-leads:screen-local": "hoa-leads"}

# Below this many calls in the window, a share is noise: 1 paid row out of 3 is
# 33% and means nothing. The ZERO_LOCAL rule still applies at any sample size,
# because "this task ran and NOTHING went local" is not a sampling artefact.
FALLBACK_MIN_ROWS = 8

# S578. Rows the daily approval renewal (foundation_renewal.py) writes while
# re-qualifying each APPROVED provider on its reviewed synthetic fixtures. It
# tags every call session_id="renewal-<stamp>-<provider>" (or "renewal-hoa").
# Those calls go to the paid providers ON PURPOSE -- they test the paid
# fallback route itself -- so they are not a local call that fell back. Counted
# as production they made intake:promise_detect read "ALL 6 went PAID" every
# day from 10-31 to 11-07, while all 26 real intake calls on CUMULUS since
# 10-01 went to vllm and all 34 on CIRRUS to ollama.
PROBE_SESSION_PREFIXES = ("renewal-",)


def _is_probe(row):
    return str(row.get("session_id") or "").startswith(PROBE_SESSION_PREFIXES)


def _ledger_rows(path, hours=24, now=None):
    """Rows from the spend ledger inside the window. Never raises."""
    from datetime import timedelta, timezone
    now = now or datetime.now(timezone.utc)
    cut = now - timedelta(hours=hours)
    out = []
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                    # spend ledger says "ts", truncation ledger says "at"
                    ts = datetime.fromisoformat(d.get("ts") or d.get("at") or "")
                except Exception:
                    continue
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cut:
                    out.append(d)
    except Exception:
        return []
    return out


def fallback_verdict(rows, tasks=None, min_rows=FALLBACK_MIN_ROWS):
    """(line, should_notify) from ledger rows. PURE -- no I/O, so it is testable.

    Two rules, deliberately different in nature:
      * ZERO_LOCAL -- the task ran and not ONE call went to a local provider.
        That is the S137 shape and it fires at ANY sample size, because it is
        not a rate, it is an absence.
      * OVER -- the paid share exceeded this task's threshold, on a sample big
        enough to mean something.
    A task with no rows at all is silent: it did not run in the window, which is
    a scheduling question, not a fallback question, and other checks own it.
    Renewal qualification rows (_is_probe) are left out of both rules and
    counted separately, so the line still says they ran.
    """
    tasks = LOCAL_FIRST_TASKS if tasks is None else tasks
    rows = [dict(r, task=LOCAL_FIRST_ALIASES.get(r.get("task"), r.get("task"))) for r in rows]
    probes = sum(1 for r in rows if r.get("task") in tasks and _is_probe(r))
    rows = [r for r in rows if not _is_probe(r)]
    seen, alarms = [], []
    for task, thr in sorted(tasks.items()):
        local = sum(1 for r in rows if r.get("task") == task
                    and r.get("provider") in LOCAL_PROVIDERS)
        paid = sum(1 for r in rows if r.get("task") == task
                   and r.get("provider") not in LOCAL_PROVIDERS)
        total = local + paid
        if not total:
            continue
        share = paid / total
        seen.append(f"{task} {paid}/{total} paid ({share:.0%})")
        if local == 0 and paid >= 1:
            alarms.append(f"{task}: ALL {paid} call(s) went PAID, none local "
                          f"-- the local path is not being used at all")
        elif task == "hoa-leads" and paid:
            # S713: failed local replies still enter the spend ledger. A daily
            # screen has too few calls for the generic rate threshold.
            alarms.append(f"{task}: paid fallback used ({paid} call(s)); "
                          "local attempts do not prove accepted decisions")
        elif share > thr and total >= min_rows:
            alarms.append(f"{task}: {share:.0%} paid ({paid}/{total}) "
                          f"over its {thr:.0%} threshold")
    note = f" ({probes} renewal probe row(s) not counted)" if probes else ""
    if not seen:
        return ("local fallback: no local-first task ran in the last 24h" + note,
                False)
    if alarms:
        return ("local fallback: " + "; ".join(alarms) + note, True)
    return ("local fallback: " + ", ".join(seen) + note, False)


def truncation_verdict(rows):
    """(line, should_notify) for cut-off LOCAL replies. PURE, so it is testable.

    S141. `finish_reason == "length"` means the model was still talking when we
    stopped it. On a PAID model that is a quality call to make. On a LOCAL one
    it is a bill: the halftime jobs read an unparseable local reply as "the
    local model could not do this" and escalate to a cloud provider, so every
    reply WE truncate buys a paid call. On 2026-09-09 that ran all day -- the
    reasoning tokens of a thinking model ate a 4,000-token budget before the
    JSON began -- and nothing recorded it. It had to be reproduced by hand.

    Any local truncation at all notifies. There is no sensible non-zero
    allowance: it is never right for us to cut our own free model off and then
    pay someone else the same question.
    """
    local = [r for r in rows if (r.get("provider") or "") in LOCAL_PROVIDERS]
    if not local:
        return ("truncation: no local reply was cut off in the last 24h", False)
    by_task = {}
    for r in local:
        by_task[r.get("task") or "(untagged)"] = by_task.get(
            r.get("task") or "(untagged)", 0) + 1
    detail = ", ".join(f"{t} x{n}" for t, n in sorted(by_task.items()))
    return (f"truncation: {len(local)} LOCAL repl(ies) cut off at max_tokens "
            f"({detail}) -- each one likely bought a PAID call", True)


def paid_empty_verdict(rows):
    """(line, should_notify) for PAID replies cut off with NO text. PURE.

    S257. truncation_verdict leaves paid cut-offs alone on purpose -- a long
    answer trimmed at the cap is a quality call. An EMPTY one is not: the whole
    budget went to thinking, the call was billed, and nothing came back. S256
    found ~240 of these (anthropic at effort=max, 09-15 -> 09-22) that nobody
    saw, because every council quietly fell back to a member answer. Any one
    notifies. Rows written before S257 carry no `empty` flag and never match,
    so the historical backlog cannot fire this.
    """
    empty = [r for r in rows if r.get("empty") is True
             and (r.get("provider") or "") not in LOCAL_PROVIDERS]
    if not empty:
        return ("empty replies: no paid reply came back empty in the last 24h", False)
    by = {}
    for r in empty:
        k = f"{r.get('task') or '(untagged)'} [{r.get('provider') or '?'}]"
        by[k] = by.get(k, 0) + 1
    detail = ", ".join(f"{t} x{n}" for t, n in sorted(by.items()))
    return (f"empty replies: {len(empty)} PAID repl(ies) returned NO text -- "
            f"all max_tokens spent thinking ({detail})", True)


def check_paid_empty(creds=None, ledger=None, now=None):
    """(line, should_notify). Same ledger as check_local_truncation. Never raises."""
    path = ledger or (HERE / "logs" / "llm_truncations.jsonl")
    return paid_empty_verdict(_ledger_rows(path, now=now))


def check_local_truncation(creds=None, ledger=None, now=None):
    """(line, should_notify). Reads this box's truncation ledger. Never raises."""
    path = ledger or (HERE / "logs" / "llm_truncations.jsonl")
    return truncation_verdict(_ledger_rows(path, now=now))


def check_local_fallback_rate(creds=None, ledger=None, now=None):
    """(line, should_notify). Reads THIS box's spend ledger. Never raises."""
    path = ledger or (HERE / "out" / "llm-spend-ledger.jsonl")
    return fallback_verdict(_ledger_rows(path, now=now))


def check_detached_jobs(creds=None):
    """(line, should_notify). S141, watcher audit item 5.

    A job a session launched and stopped watching can die -- OOM, a reboot, a
    dropped ssh -- and leave behind exactly what a SLOW job leaves behind,
    which is nothing. detached.py has such jobs write a marker on start and
    update it on exit; this is the thing that reads them, so a marker nobody
    looks at is still looked at. Never raises."""
    try:
        sys.path.insert(0, str(HERE))
        import detached
        problems, ok = detached.sweep_verdict(detached.load_markers())
    except Exception as e:  # noqa: BLE001
        return (f"detached jobs: sweep failed ({type(e).__name__}: {e})", False)
    if problems:
        return ("detached jobs: " + "; ".join(problems[:3])
                + (f" (+{len(problems)-3} more)" if len(problems) > 3 else ""),
                True)
    return (f"detached jobs: {ok} marker(s), none unaccounted for", False)


# ── Tailnet reachability (S173) ──────────────────────────────────────────────
# CIRRUS sat OFF the tailnet for 21 days and nothing said so. Every existing
# check watched whether JOBS ran, and they all ran -- ssh reaches CIRRUS over
# the Cloudflare tunnel, so losing the tailnet cost us a fallback path silently.
# Root cause was `brew services start tailscale` on 2026-09-05 starting a fresh
# daemon with an EMPTY state file: service up, node logged out, and "started
# successfully" reported as if that were the same thing.
#
# THE DESIGN POINT: a box that is off the tailnet cannot report that it is off
# the tailnet. So this checks BOTH directions -- the local daemon's own backend
# state, AND every expected peer as seen from here. Run on two boxes, each
# covers the other's blind spot; run on one, it still catches its own logout.
#
# Only SERVERS are expected up. A laptop being offline is normal, and a check
# that flags it every day is a check that gets muted (rule 3b).
TAILSCALE_BINS = ("/opt/homebrew/bin/tailscale", "/usr/local/bin/tailscale",
                  "/usr/bin/tailscale", "tailscale")
TAILNET_EXPECT = ("cirrus", "cumulus1", "cumulus2")


def tailnet_verdict(status, expect=TAILNET_EXPECT, now=None):
    """(problems, summary) from a parsed `tailscale status --json` dict.

    Pure and offline so the selftest can drive it with fixtures -- the IO lives
    in check_tailnet(). Reads only named fields; the JSON also carries node
    public keys and this must never echo them (SECRET-EXPOSURE-PREVENTION).
    """
    from datetime import timezone          # module imports only datetime+timedelta
    now = now or datetime.now(timezone.utc)
    problems = []

    state = (status or {}).get("BackendState") or "unknown"
    self_ = (status or {}).get("Self") or {}
    self_host = (self_.get("HostName") or "?").lower()
    if state != "Running":
        # NeedsLogin is the 2026-09-05 CIRRUS failure exactly.
        problems.append(f"THIS node ({self_host}) is not on the tailnet: "
                        f"BackendState={state}")
    elif not self_.get("Online"):
        problems.append(f"THIS node ({self_host}) reports Online=False")

    if problems:
        # STOP HERE when the local node is the problem. A logged-out node sees
        # no peers at all, so evaluating them would report every healthy box as
        # ABSENT -- three alarms for one fault, two of them accusing machines
        # that are fine. Measured on CIRRUS the day this shipped: it named
        # cumulus1 and cumulus2 absent while both were up. A check that blames
        # the wrong box is worse than a quiet one, because the next person stops
        # believing it.
        return problems, "peers unknowable while this node is off the tailnet"

    seen = {}
    for peer in ((status or {}).get("Peer") or {}).values():
        h = (peer.get("HostName") or "").lower()
        # S576: a stale record keeps the OS hostname (only its DNS name becomes
        # "cirrus-1"), so a re-registered box appears TWICE. Last-one-wins let
        # the dead record shadow the live one and report a healthy CIRRUS
        # OFFLINE. An online record for the name wins.
        if h and (h not in seen or (peer.get("Online") and not seen[h].get("Online"))):
            seen[h] = peer

    for want in expect:
        w = want.lower()
        if w == self_host:
            continue                      # covered by the Self checks above
        peer = seen.get(w)
        if peer is None:
            # Also how a rename is caught: re-authenticating a node whose old
            # record still holds the name comes back as "cirrus-1", and the
            # expected "cirrus" then goes ABSENT rather than silently passing.
            problems.append(f"{want} is ABSENT from the tailnet (renamed? removed?)")
            continue
        if peer.get("Online"):
            continue
        age = ""
        ls = peer.get("LastSeen") or ""
        try:
            t = datetime.fromisoformat(ls.replace("Z", "+00:00"))
            days = (now - t).days
            age = f", last seen {days}d ago" if days >= 1 else ", last seen <1d ago"
        except Exception:  # noqa: BLE001 -- a missing/odd timestamp must not hide the offline
            age = f", last seen {ls or 'unknown'}"
        problems.append(f"{want} is OFFLINE{age}")

    online = [w for w in expect
              if w.lower() == self_host or (seen.get(w.lower()) or {}).get("Online")]
    summary = f"{len(online)}/{len(expect)} expected node(s) online"
    return problems, summary


def check_tailnet(creds=None):
    """(line, should_notify). S173. Never raises."""
    import subprocess                     # not a module-level import in this file
    expect = tuple((creds or {}).get("tailnet_expect") or TAILNET_EXPECT)
    raw, last_err = "", ""
    for b in TAILSCALE_BINS:
        try:
            r = subprocess.run([b, "status", "--json"], capture_output=True,
                               text=True, timeout=20)
            if r.returncode == 0 and r.stdout.strip():
                raw = r.stdout
                break
            last_err = (r.stderr or r.stdout or "").strip()[:120]
        except FileNotFoundError:
            continue
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
    if not raw:
        # No tailscale, or the daemon is down. That is a FINDING, not a pass:
        # an empty probe is a missing measurement, never a negative one (T76).
        return (f"tailnet: could not read status ({last_err or 'no tailscale binary'})",
                True)
    try:
        status = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        return (f"tailnet: unparseable status ({type(e).__name__})", True)

    problems, summary = tailnet_verdict(status, expect)
    if problems:
        return ("tailnet: " + "; ".join(problems[:3])
                + (f" (+{len(problems)-3} more)" if len(problems) > 3 else ""), True)
    return (f"tailnet: {summary}", False)


# ── Endpoint config vs REALITY (S141, watcher audit item 4) ──────────────────
# `serve-tp2.sh` says what we ASK the engine for. It does not say what the
# engine DID. vLLM resolves several of those flags against what the hardware
# and the installed wheels actually support, and when the answer is "no" it
# picks something else and logs one INFO line:
#
#   Using FLASHINFER attention backend out of potential backends:
#     ['FLASHINFER', 'TRITON_ATTN']
#
# The list is the point. A box that quietly resolved to TRITON_ATTN would serve
# every request, pass the watchdog's completion probe, pass access_check, and
# be slower and differently-numeric than the one we benchmarked -- with nothing
# anywhere saying so. That is the same silhouette as the S139 crash-loop (nvcc
# missing from the Ray workers' PATH), minus the crash that made it visible.
#
# So this reads the ENGINE's own boot lines, not the launch script and not the
# unit file, and compares them against what we believe we are running.
ENDPOINT_UNIT = "vllm-tp2"
ENDPOINT_EXPECT = {
    # what we benchmarked and what the plan's numbers assume (S139, S141)
    "backend": "FLASHINFER",
    "kv_cache_dtype": "float8",
}


def parse_endpoint_boot(text):
    """Boot log -> {backend, kv_cache_dtype, kv_tokens, alternatives}. PURE.

    Reads the LAST occurrence of each fact, which is the most recent boot.
    Missing keys stay None: an absent line is an unknown, never a pass (T76).
    """
    out = {"backend": None, "kv_cache_dtype": None, "kv_tokens": None,
           "alternatives": []}
    for line in (text or "").splitlines():
        m = re.search(r"Using (\w+) attention backend out of potential "
                      r"backends: \[([^\]]*)\]", line)
        if m:
            out["backend"] = m.group(1)
            out["alternatives"] = [x.strip().strip("'\"")
                                   for x in m.group(2).split(",") if x.strip()]
        m = re.search(r"kv_cache_dtype=torch\.(\w+)", line)
        if m:
            out["kv_cache_dtype"] = m.group(1)
        m = re.search(r"GPU KV cache size: ([\d,]+) tokens", line)
        if m:
            out["kv_tokens"] = int(m.group(1).replace(",", ""))
    return out


def endpoint_config_verdict(facts, expect=None):
    """(line, should_notify) comparing resolved facts to what we expect. PURE."""
    expect = ENDPOINT_EXPECT if expect is None else expect
    if facts is None:
        return ("endpoint config: no TP=2 endpoint on this box", False)
    if not any(facts.get(k) for k in ("backend", "kv_cache_dtype", "kv_tokens")):
        return ("endpoint config: UNREADABLE — the boot log gave no engine "
                "facts, so nothing was verified (not 'fine')", True)
    bad = []
    got_backend = facts.get("backend")
    if got_backend and got_backend.upper() != expect["backend"].upper():
        alts = ", ".join(facts.get("alternatives") or []) or "?"
        bad.append(f"attention backend resolved to {got_backend}, not "
                   f"{expect['backend']} (candidates were: {alts}) — every "
                   f"request still succeeds, and the benchmarks no longer apply")
    got_kv = (facts.get("kv_cache_dtype") or "")
    if got_kv and expect["kv_cache_dtype"] not in got_kv:
        bad.append(f"kv cache dtype is {got_kv}, not {expect['kv_cache_dtype']} "
                   f"— the fp8 KV pool (1.46x) is not in effect")
    detail = (f"backend={got_backend or '?'}, kv={got_kv or '?'}, "
              f"pool={facts.get('kv_tokens') or '?'} tokens")
    if bad:
        return ("endpoint config DRIFTED: " + "; ".join(bad) + f" [{detail}]", True)
    return (f"endpoint config: as configured ({detail})", False)


def _endpoint_boot_log():
    """The current boot's log for the endpoint unit, or None if not this box."""
    import subprocess
    try:
        r = subprocess.run(["systemctl", "--user", "show", ENDPOINT_UNIT,
                            "-p", "ActiveEnterTimestamp", "--value"],
                           capture_output=True, text=True, timeout=20)
        since = (r.stdout or "").strip()
        if r.returncode != 0 or not since:
            return None
        j = subprocess.run(["journalctl", "--user", "-u", ENDPOINT_UNIT,
                            "--since", since, "--no-pager"],
                           capture_output=True, text=True, timeout=60)
        return j.stdout if j.returncode == 0 else None
    except Exception:
        return None


def check_endpoint_config(creds=None):
    """(line, should_notify). Never raises."""
    log = _endpoint_boot_log()
    if log is None:
        return endpoint_config_verdict(None)
    return endpoint_config_verdict(parse_endpoint_boot(log))


# S141. How long a STANDING version-drift condition stays quiet between
# reminders. Not daily (that is nagging, and it gets the channel muted) and not
# never (that is amnesia, which is how CIRRUS sat three days on a model that
# would not load).
RUNTIME_NAG_DAYS = 7


def _days_since(stamp):
    """Whole days since a 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM' stamp, or None."""
    if not stamp:
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return (datetime.now() - datetime.strptime(stamp, fmt)).days
        except Exception:
            continue
    return None


def check_local_runtime():
    """(line, should_notify). Never raises — a drift check must not break the
    health run it rides along with."""
    try:
        cur = _installed_ollama()
        if not cur:
            return ("ollama: NOT INSTALLED or unreadable on this box", False)
        latest = _latest_ollama()
        if not latest:
            # Say so. An unreachable release API is not "up to date" — that
            # silent-zero reading is the failure this whole file guards against.
            return (f"ollama {cur} installed; latest UNKNOWN (release API "
                    f"unreachable) — drift not checked", False)
        if _ver_tuple(cur) >= _ver_tuple(latest):
            return (f"ollama {cur} — current (latest {latest})", False)

        return _standing_notify(RUNTIME_STATE, latest,
                                f"ollama {cur} is BEHIND latest {latest}",
                                {"installed": cur})
    except Exception as e:  # noqa: BLE001
        return (f"ollama drift check failed: {type(e).__name__}: {e}", False)


def _standing_notify(state_path, key, line, extra, still="still behind"):
    """(line, notify) on the S141 cadence for a STANDING condition. `key` is
    what counts as news (the upstream release for a runtime); a key that
    never changes gives a plain weekly reminder."""
    # ── S141, watcher audit item 3: once-only vs. nagging ───────────────
    # The original rule notified once per NEW upstream release and then
    # went quiet, for a good reason that is written above this line in
    # every previous version: a finding repeated every morning while nobody
    # acts is how an alert channel gets muted (T9), and this one repeats for
    # weeks by design because the fix is a deliberate upgrade.
    #
    # T78 says the opposite and is also right: a STANDING CONDITION that
    # stops being mentioned has been silently accepted. CIRRUS sat on
    # ollama 0.24.0 while its configured model could not load, and the
    # drift line had long since gone quiet.
    #
    # Both are right in different regimes, so the answer is neither side --
    # it is a CADENCE. Speak on the day a new release lands, then hold for
    # a week, then speak again while it is still true, saying how long it
    # has been. Daily is nagging; never is amnesia; weekly-with-an-age is
    # a reminder.
    #
    # Note this is only correct for a standing CONDITION. The sibling
    # checks -- a new cloud model, a changed registry digest -- are EVENTS,
    # true once, and they correctly stay once-only.
    prev = {}
    try:
        prev = json.loads(state_path.read_text())
    except Exception:
        pass
    new_release = prev.get("notified_latest") != key
    since = _days_since(prev.get("at"))
    due = (since is not None and since >= RUNTIME_NAG_DAYS)
    notify = new_release or due
    first_seen = prev.get("first_seen") or datetime.now().strftime("%Y-%m-%d")
    if new_release:
        first_seen = datetime.now().strftime("%Y-%m-%d")
    else:
        age = _days_since(first_seen)
        if age:
            line += f" — {still} after {age}d"
    if notify:
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(
                {"notified_latest": key, **extra,
                 "first_seen": first_seen,
                 "at": datetime.now().strftime("%Y-%m-%d %H:%M")}, indent=2) + "\n")
        except Exception:
            pass
    return (line, notify)


# ── cloudflared + OS package drift (S510) ────────────────────────────────────
# Buddy, 2026-10-26, after Cloudflare's eMudhra advisory found every connector
# months behind (CIRRUS 2026.6.1, cumulus1 2026.7.3; fix is >= 2026.10.2): "I
# thought we had a process that make sure we were using update software."
# We did -- the S91 block above -- but it watched ONE runtime, ollama. Nothing
# watched the tunnel that every route into both boxes depends on, and nothing
# watched the OS packages: cumulus1 had 479 pending (315 security) behind an
# apt-daily timer that had not refreshed its lists since 2026-08-31. (S515
# correction: the cause is NVIDIA's /etc/apt/apt.conf.d/99update-notifier-nvidia
# setting Update-Package-Lists "0", so apt.systemd.daily exits 0 doing nothing;
# the networkd wait-online timeout is real but ignored. T160.) cumulus1's
# cloudflared came from a bare .deb with no repo behind it, so even a working
# apt would not list it. Report-only: cloudflared_update.py (S515) does the
# upgrade, one box per night, and this check shows its last result.
CLOUDFLARED_STATE = HERE / "logs" / "runtime-drift-cloudflared.json"
CLOUDFLARED_RELEASES = "https://api.github.com/repos/cloudflare/cloudflared/releases/latest"
CLOUDFLARED_UPDATE_STATE = HERE / "logs" / "cloudflared-update.json"
PACKAGE_STATE = HERE / "logs" / "package-backlog.json"
APT_STAMP = Path("/var/lib/apt/periodic/update-success-stamp")
APT_STALE_DAYS = 3


def _running_cloudflared():
    """Version the RUNNING connector reports on its metrics port. The binary
    can be upgraded while the old process keeps serving -- the S91 trap."""
    for port in range(20241, 20246):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=3) as r:
                m = re.search(r'^build_info\{[^}]*version="([0-9][0-9.]*)"',
                              r.read().decode(errors="replace"), re.M)
            if m:
                return m.group(1)
        except Exception:
            continue
    return ""


def _installed_cloudflared():
    for exe in (str(Path.home() / ".local/share/cowork-cloudflared/cloudflared"),
                "/opt/homebrew/bin/cloudflared", "/usr/bin/cloudflared",
                "/usr/local/bin/cloudflared"):
        try:
            r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20)
            m = re.search(r"version ([0-9][0-9.]*)", r.stdout + r.stderr)
            if m:
                return m.group(1)
        except Exception:
            continue
    return ""


def _latest_cloudflared():
    try:
        req = urllib.request.Request(
            CLOUDFLARED_RELEASES, headers={"User-Agent": "cirrus-modelhealth"})
        with urllib.request.urlopen(req, timeout=25) as r:
            return (json.loads(r.read().decode()).get("tag_name") or "").lstrip("v")
    except Exception:
        return ""


def check_cloudflared():
    """(line, should_notify). Never raises."""
    try:
        running, binary = _running_cloudflared(), _installed_cloudflared()
        if not running and not binary:
            return ("cloudflared: not installed on this box", False)
        cur = running or binary
        src = "running" if running else "binary; running connector UNREADABLE"
        latest = _latest_cloudflared()
        if not latest:
            return (f"cloudflared {cur} ({src}); latest UNKNOWN (release API "
                    f"unreachable) — drift not checked", False)
        if _ver_tuple(cur) >= _ver_tuple(latest):
            return (f"cloudflared {cur} ({src}) — current (latest {latest})", False)
        line = f"cloudflared {cur} ({src}) is BEHIND latest {latest}"
        if running and binary and _ver_tuple(binary) > _ver_tuple(running):
            line += f"; binary {binary} is installed — restart the connector"
        try:
            job = json.loads(CLOUDFLARED_UPDATE_STATE.read_text())
            line += (f"; auto-update {job.get('at', '?')}: {job.get('result', '?')}"
                     + (f" ({job['detail']})" if job.get("detail") else ""))
        except FileNotFoundError:
            line += "; auto-update has never run on this box"
        except Exception as e:  # noqa: BLE001
            line += f"; auto-update state unreadable ({type(e).__name__})"
        return _standing_notify(CLOUDFLARED_STATE, latest, line, {"installed": cur})
    except Exception as e:  # noqa: BLE001
        return (f"cloudflared drift check failed: {type(e).__name__}: {e}", False)


def _package_backlog():
    """{"tool", "pending", "security", "lists_age"} for THIS box, or None."""
    env = dict(os.environ, LC_ALL="C", HOME=str(Path.home()), HOMEBREW_NO_ENV_HINTS="1")
    if sys.platform == "darwin":
        brew = "/opt/homebrew/bin/brew"
        if not os.path.exists(brew):
            return None
        r = subprocess.run([brew, "outdated", "--quiet"], capture_output=True,
                           text=True, timeout=300, env=env)
        if r.returncode != 0:
            raise RuntimeError(f"brew outdated rc={r.returncode}: {r.stderr.strip()[:120]}")
        return {"tool": "brew", "pending": r.stdout.split(), "security": None,
                "lists_age": None}
    if not shutil.which("apt"):
        return None
    r = subprocess.run(["apt", "list", "--upgradable"], capture_output=True,
                       text=True, timeout=120, env=env)
    rows = [l.split()[0] for l in r.stdout.splitlines() if "/" in l.split(" ")[0]]
    age = None
    if APT_STAMP.exists():
        age = (datetime.now() - datetime.fromtimestamp(APT_STAMP.stat().st_mtime)).days
    return {"tool": "apt", "pending": [x.split("/")[0] for x in rows],
            "security": [x.split("/")[0] for x in rows if "-security" in x],
            "lists_age": age}


def check_package_backlog(backlog=None):
    """(line, should_notify). Weekly while anything is pending. Never raises."""
    try:
        b = backlog if backlog is not None else _package_backlog()
        if b is None:
            return ("packages: no brew/apt on this box — not checked", False)
        n = len(b["pending"])
        if b["tool"] == "brew":
            line = f"brew: {n} outdated"
            if n:
                line += ": " + ", ".join(b["pending"][:10]) + (" …" if n > 10 else "")
            problem = n > 0
        else:
            line = f"apt: {n} pending, {len(b['security'])} security"
            age = b["lists_age"]
            stale = age is None or age > APT_STALE_DAYS
            if age is None:
                line += "; list refresh time UNKNOWN — counts unverified"
            elif stale:
                line += (f"; package lists {age}d STALE (apt-daily is not "
                         f"refreshing) — the real backlog is larger")
            problem = bool(b["security"]) or stale
        if not problem:
            return (line + " — nothing needs attention", False)
        return _standing_notify(PACKAGE_STATE, b["tool"], line, {"pending": n},
                                still="still pending")
    except Exception as e:  # noqa: BLE001
        return (f"package backlog check failed: {type(e).__name__}: {e}", False)


# ── Sending-domain mail authentication (S576) ────────────────────────────────
# 2026-11-06: Outlook/Hotmail began hard-rejecting every CUMULUS send with
# "550 5.7.1 ... lacks SPF/DKIM/DMARC Auth Records". cumulustask.com had SPF and
# DKIM but had never had a DMARC record, and nothing watched the domain's DNS,
# so the first sign was a client's bounced digest. This reads the three records
# receivers read, from public DNS, every morning. Missing or malformed is an
# OUTAGE, told every run until fixed. A record that changed but still parses is
# an EVENT, told once. Only the box's own sending domain, and only one we own:
# gmail.com and the like are the provider's job, so CIRRUS stays quiet.
MAIL_AUTH_STATE = HERE / "logs" / "mail-auth.json"
PROVIDER_MAIL_DOMAINS = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com",
                         "live.com", "icloud.com", "me.com", "yahoo.com"}
MAIL_AUTH_SPF_INCLUDE = "_spf.google.com"   # we send through smtp.gmail.com
MAIL_AUTH_DKIM_SELECTOR = "google"
_ANSWERED = ("NOERROR", "NXDOMAIN")         # a real answer; anything else is unmeasured


def parse_dig_txt(text):
    """`dig +noall +comments +answer TXT` output -> (rcode, [txt, ...]). PURE.
    rcode is the reply header's status, or None when there was no reply.
    Multi-string TXT records are joined, as receivers join them."""
    m = re.search(r"status:\s*([A-Z]+)", text or "")
    txts = []
    for line in (text or "").splitlines():
        parts = line.split(None, 4)
        if not line.startswith(";") and len(parts) == 5 and parts[3] == "TXT":
            txts.append("".join(re.findall(r'"((?:[^"\\]|\\.)*)"', parts[4])))
    return (m.group(1) if m else None), txts


def dig_txt(name, run=None):
    """(rcode, txts) for one name, with one retry: a resolver blip at 05:30 is a
    missing measurement, not a missing record (T76)."""
    run = run or subprocess.run
    rcode = None
    for _ in range(2):
        try:
            r = run(["dig", "+time=5", "+tries=2", "+noall", "+comments", "+answer",
                     "TXT", name], capture_output=True, text=True, timeout=30)
            rcode, txts = parse_dig_txt(r.stdout)
            if rcode in _ANSWERED:
                return rcode, txts
        except Exception as e:  # noqa: BLE001
            rcode = type(e).__name__
    return rcode, []


def mail_auth_verdict(looked, spf_include=MAIL_AUTH_SPF_INCLUDE):
    """(problems, records) from {'spf'|'dkim'|'dmarc': (rcode, txts)}. PURE.
    `records` holds the one record per kind that receivers use, for change
    detection. Problem text carries no Markdown metacharacters: the alert is
    legacy Markdown and DNS names are full of underscores."""
    problems, records = [], {}
    for kind, label in (("spf", "SPF"), ("dkim", "DKIM"), ("dmarc", "DMARC")):
        rcode, txts = looked.get(kind) or (None, [])
        if rcode not in _ANSWERED:
            problems.append(f"{label} lookup failed ({rcode or 'no reply'}), not measured")
            continue
        low = [t.strip() for t in txts]
        if kind == "spf":
            recs = [t for t in low if t.lower() == "v=spf1" or t.lower().startswith("v=spf1 ")]
        elif kind == "dmarc":
            recs = [t for t in low if t.upper().startswith("V=DMARC1")]
        else:
            recs = [t for t in low if re.search(r"(^|;)\s*p=", t)]
        if not recs:
            problems.append(f"NO {label} record"
                            + (" (Outlook and Hotmail reject our mail without it)"
                               if kind == "dmarc" else ""))
            continue
        if len(recs) > 1 and kind != "dkim":
            problems.append(f"{len(recs)} {label} records (receivers treat that as an error)")
            continue
        rec = recs[0]
        if kind == "spf":
            if f"include:{spf_include}" not in rec.lower():
                problems.append("SPF does not authorize Google's mail servers")
                continue
            if rec.lower().rstrip().endswith("+all"):
                problems.append("SPF lets any server send as us (+all)")
                continue
        elif kind == "dkim":
            if re.search(r"(^|;)\s*p=\s*(;|$)", rec):
                problems.append("DKIM key is REVOKED (empty p=)")
                continue
        elif not re.search(r";\s*p=\s*(none|quarantine|reject)\b", rec, re.I):
            problems.append("DMARC record has no valid policy (p=)")
            continue
        records[kind] = rec
    return problems, records


def check_mail_auth(creds=None, lookup=None, state_path=None):
    """(line, should_notify). S576. Never raises."""
    import hashlib
    try:
        creds = creds or {}
        domain = str(creds.get("outlook_email") or "").rpartition("@")[2].strip().lower()
        if not domain:
            return ("no sending address configured, not checked", False)
        if domain in PROVIDER_MAIL_DOMAINS:
            return (f"{domain} is provider-managed, not checked", False)
        lookup = lookup or dig_txt
        selector = creds.get("dkim_selector") or MAIL_AUTH_DKIM_SELECTOR
        problems, records = mail_auth_verdict({
            "spf": lookup(domain),
            "dkim": lookup(f"{selector}._domainkey.{domain}"),
            "dmarc": lookup(f"_dmarc.{domain}")})
        if problems:
            return (f"{domain}: " + "; ".join(problems), True)
        state_path = state_path or MAIL_AUTH_STATE
        fps = {k: hashlib.sha256(v.encode()).hexdigest()[:16] for k, v in records.items()}
        prev = {}
        try:
            prev = json.loads(state_path.read_text())
        except Exception:  # noqa: BLE001 -- first run: this run is the baseline
            pass
        old = prev.get("fp") if prev.get("domain") == domain else None
        changed = [k.upper() for k in fps if old and old.get(k) not in (None, fps[k])]
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(
                {"domain": domain, "fp": fps,
                 "last_ok": datetime.now().strftime("%Y-%m-%d %H:%M")}, indent=2) + "\n")
        except Exception:  # noqa: BLE001
            pass
        if changed:
            return (f"{domain}: {', '.join(changed)} record CHANGED since "
                    f"{prev.get('last_ok', '?')}, still valid", True)
        return (f"{domain}: SPF, DKIM and DMARC present", False)
    except Exception as e:  # noqa: BLE001
        return (f"check failed: {type(e).__name__}: {e}"[:200], True)


MODEL_DRIFT_STATE = HERE / "logs" / "model-drift.json"
OLLAMA_TAGS = "http://127.0.0.1:11434/api/tags"
OLLAMA_REGISTRY = "https://registry.ollama.ai/v2/%s/manifests/%s"

# S349 — the serving regression's signature. /usr/local/bin/ollama is what the
# serve daemon launches, and the Ollama.app auto-updater can silently repoint
# that link at the app bundle. The bundle's own binary was 0.24.0 (May build)
# while the full 0.33.3 runtime stayed in /usr/local/ollama-0.33.3 — so the
# server came up, answered /api/tags, and 500'd on every configured-model load
# with "unknown model architecture". Detection-only, same policy as the drift
# check above: the upgrade stays a decision.
SERVE_LINK_STATE = HERE / "logs" / "serve-link.json"
SERVE_LINK = "/usr/local/bin/ollama"


def check_serving_link(link=SERVE_LINK,
                       runtime_glob="/usr/local/ollama-*"):
    """(line, should_notify). Says WHICH binary the serving CLI link resolves
    to, whenever that is not the installed full-runtime layout.

    Deliberately narrow. It only speaks on a box that USES the
    /usr/local/ollama-* full-runtime repair layout (CIRRUS's), so Linux nodes
    — where the binary is installed by a different mechanism — get no line at
    all and their daily output is untouched.

    Event semantics, not standing: a load failure already notifies EVERY run
    (S137) and the drift line already nags weekly (S141). Both fire on this
    exact regression — which is how S349 was finally caught — so a third
    voice repeating it daily is how an alert channel gets muted (T9). This
    check notifies ONCE per new non-runtime target: enough to turn "the model
    cannot load" into "this is the repoint, here is where, here is the
    repair" the same morning it happens.
    """
    import glob as _glob
    roots = sorted({
        os.path.dirname(os.path.realpath(g))
        for g in _glob.glob(runtime_glob)
        if os.path.isdir(g)
    })
    if not roots:
        return ("", False)
    try:
        if not os.path.exists(link):
            line = (f"{link} MISSING — the daemon has no CLI to launch; "
                    f"full runtime(s) present under {roots[0]}")
        else:
            target = os.path.realpath(link)
            in_runtime = any(
                target == r or target.startswith(r + os.sep) for r in roots)
            if in_runtime:
                # Serving the full runtime as intended. Clear the event state
                # so a FUTURE repoint notifies, even if the target comes back.
                try:
                    SERVE_LINK_STATE.unlink()
                except FileNotFoundError:
                    pass
                except Exception:
                    pass
                return ("", False)
            line = (f"{link} -> {target} — NOT a "
                    f"/usr/local/ollama-* runtime ({roots[0]} present); an app "
                    f"bundle may have repointed the serving CLI. The S349 "
                    f"shape: server up, /api/tags fine, load 500s with "
                    f"'unknown model architecture'. Repair: restore the link "
                    f"and restart the serve unit (runner cirrus-ollama-upgrade "
                    f"args.mode=apply does both).")
    except Exception as e:  # noqa: BLE001
        return (f"serving-link check failed: {type(e).__name__}: {e}", False)
    prev = {}
    try:
        prev = json.loads(SERVE_LINK_STATE.read_text())
    except Exception:
        pass
    notify = prev.get("last_flagged") != line
    if notify:
        try:
            SERVE_LINK_STATE.parent.mkdir(parents=True, exist_ok=True)
            SERVE_LINK_STATE.write_text(json.dumps(
                {"last_flagged": line,
                 "at": datetime.now().strftime("%Y-%m-%d %H:%M")},
                indent=2) + "\n")
        except Exception:
            pass
    return (line, notify)


def _registry_digest(name):
    """sha256 of the registry's CURRENT manifest for this tag, or "" if unknown.

    Ollama's registry sits behind Cloudflare and does NOT return the
    Docker-Content-Digest header, so the digest has to be computed from the
    manifest bytes. That is what the digest IS — sha256 of the canonical
    manifest — so this is the real comparison, not an approximation of one.
    """
    import hashlib
    if ":" not in name:
        return ""
    repo, tag = name.split(":", 1)
    path = repo if "/" in repo else "library/" + repo
    try:
        req = urllib.request.Request(
            OLLAMA_REGISTRY % (path, tag),
            headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json",
                     "User-Agent": "cirrus-modelhealth"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return hashlib.sha256(r.read()).hexdigest()
    except Exception:
        return ""


def check_model_drift():
    """(line, should_notify) — are our LOCAL model tags still what the registry
    ships? Never raises.

    Buddy, 2026-09-01: "can we also make sure our agents are keeping track of our
    model releases too." check_local_runtime() watches the ollama RUNTIME; this
    watches the MODELS running on it. An ollama tag is mutable — `qwen2.5:14b`
    can be rebuilt upstream and the copy on disk silently becomes months old,
    which is exactly the state CIRRUS was in (three-month-old weights) with
    nothing able to say so.

    Verified against a control before shipping: qwen3.8:27b, pulled the same day,
    reports CURRENT. A check that flagged everything would be worse than none.
    """
    try:
        with urllib.request.urlopen(OLLAMA_TAGS, timeout=20) as r:
            models = (json.loads(r.read()) or {}).get("models") or []
    except Exception:
        return ("models: no local ollama to inspect", False)
    if not models:
        return ("models: ollama is running but holds no models", False)

    stale, unknown, current = [], [], 0
    for m in models:
        name = m.get("name") or ""
        local = (m.get("digest") or "").replace("sha256:", "")
        remote = _registry_digest(name)
        if not remote:
            # An unreachable registry is NOT "up to date". Same rule as the
            # runtime check: silence and agreement must not render the same.
            unknown.append(name)
        elif local and local != remote:
            stale.append(name)
        else:
            current += 1

    parts = ["%d current" % current]
    if stale:
        parts.append("%d STALE (%s)" % (len(stale), ", ".join(sorted(stale)[:4])))
    if unknown:
        parts.append("%d unchecked (%s)" % (len(unknown), ", ".join(sorted(unknown)[:3])))
    line = "models: " + " · ".join(parts)

    if not stale:
        return (line, False)

    # Notify once per (model, new digest), not daily. Refreshing a tag is a
    # deliberate `ollama pull` on a box serving live jobs, so this can sit
    # unactioned for a while — and a nightly repeat would train it to be ignored.
    prev = {}
    try:
        prev = json.loads(MODEL_DRIFT_STATE.read_text())
    except Exception:
        pass
    seen = prev.get("notified") or {}
    fresh = [n for n in stale if seen.get(n) != _registry_digest(n)]
    if fresh:
        try:
            MODEL_DRIFT_STATE.parent.mkdir(parents=True, exist_ok=True)
            for n in stale:
                seen[n] = _registry_digest(n)
            MODEL_DRIFT_STATE.write_text(json.dumps(
                {"notified": seen,
                 "at": datetime.now().strftime("%Y-%m-%d %H:%M")}, indent=2) + "\n")
        except Exception:
            pass
    return (line, bool(fresh))


CLOUD_MODELS_STATE = HERE / "logs" / "cloud-models.json"

# Non-text modalities. A new image/audio/embedding model is a real release but
# not one that affects any lane we run, and reporting it trains the channel to
# be ignored.
_MODALITY_NOISE = ("image", "tts", "audio", "video", "embed", "robotics",
                   "transcribe", "whisper", "dall-e", "moderation", "realtime",
                   "computer-use", "vision", "lyria", "nano-banana", "veo",
                   "imagen", "sora", "rerank", "guard")

_LIST_ENDPOINTS = {
    "anthropic": ("https://api.anthropic.com/v1/models",
                  lambda k: {"x-api-key": k, "anthropic-version": "2023-06-01"}),
    "openai":    ("https://api.openai.com/v1/models",
                  lambda k: {"Authorization": "Bearer " + k}),
    "grok":      ("https://api.x.ai/v1/models",
                  lambda k: {"Authorization": "Bearer " + k}),
    "deepseek":  ("https://api.deepseek.com/v1/models",
                  lambda k: {"Authorization": "Bearer " + k}),
    "kimi":      ("https://api.moonshot.ai/v1/models",
                  lambda k: {"Authorization": "Bearer " + k}),
}


def _list_cloud_models(provider, creds):
    """Model ids a provider currently offers this key, or None if unreachable.

    None and empty-set are DELIBERATELY different: an unreachable provider must
    not read as "nothing new". Keys are used to build the request and are never
    returned or printed.
    """
    key = creds.get(_KEY_FIELD_CLOUD.get(provider, ""))
    if not key:
        return None
    try:
        if provider == "gemini":
            url = ("https://generativelanguage.googleapis.com/v1beta/models?key="
                   + urllib.parse.quote(key))
            req = urllib.request.Request(url, headers={"User-Agent": "cirrus-modelhealth"})
        else:
            url, hdrs = _LIST_ENDPOINTS[provider]
            req = urllib.request.Request(url, headers=hdrs(key))
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read())
        rows = d.get("data") or d.get("models") or []
        return {(m.get("id") or m.get("name", "")).split("/")[-1] for m in rows if m}
    except Exception:
        return None


_KEY_FIELD_CLOUD = {
    "anthropic": "anthropic_api_key", "gemini": "gemini_api_key",
    "openai": "openai_api_key", "grok": "grok_api_key",
    "deepseek": "deepseek_api_key", "kimi": "kimi_api_key",
}


def check_configured_model_delisted(creds):
    """(line, should_notify) — is a model we RUN no longer offered by its provider?

    S146, 2026-09-10, and it was live the day it was written. Buddy forwarded a
    DeepSeek notice: v4.1 is out, v4 unsupported after the 14th. We run
    `deepseek-v4-flash`. The provider's own /v1/models offered this key exactly
    `deepseek-flash` and `deepseek-v4-pro` -- ours was already gone from the
    list, four days ahead of the cutoff.

    Nothing here would have said so. There were two checks and neither asks this
    question:

      * check_cloud_model_releases() reports ids that are NEW. Additions, not
        removals. It ran that same evening and said "NEW: openai gpt-live-1".
      * test_model() makes a tiny live call, and a deprecated-but-not-yet-retired
        model ANSWERS. modelhealth printed "healthy: deepseek=deepseek-v4-flash"
        while the model was already delisted.

    So the working check and the release check agreed, and both were looking past
    the thing that will break on the 15th. T78 in one line: installed != fresh !=
    current-version != WORKS. "Works today" is not "supported tomorrow", and the
    provider says which is which by listing it or not.

    None from _list_cloud_models means UNREACHABLE and is reported as unchecked,
    never as delisted -- accusing a provider of retiring a model because the
    network blinked would get this muted in a week.
    """
    try:
        delisted, unchecked, checked = [], [], 0
        for prov in sorted(_KEY_FIELD_CLOUD):
            if not creds.get(_KEY_FIELD_CLOUD[prov]):
                continue
            cur = (creds.get(MODEL_FIELD.get(prov, "")) or "").strip()
            if not cur:
                continue
            ids = _list_cloud_models(prov, creds)
            if ids is None:
                unchecked.append(prov)
                continue
            checked += 1
            if cur not in ids:
                offered = ", ".join(sorted(ids)[:6]) or "(nothing)"
                delisted.append(f"{prov}={cur} NOT offered (this key sees: {offered})")

        parts = []
        if delisted:
            parts.append("DELISTED — a model we RUN is no longer offered: "
                         + "; ".join(delisted)
                         + ". It may still answer until the provider retires it; "
                           "re-pin before it stops.")
        if unchecked:
            parts.append("unchecked (unreachable): " + ", ".join(unchecked))
        if not parts:
            parts.append(f"all {checked} configured cloud model(s) still offered")
        return ("delist: " + " · ".join(parts), bool(delisted))
    except Exception as e:
        return ("delist: check failed: %s" % type(e).__name__, False)


def build_note(info):
    """The ledger note for one run. Self-contained (S150).

    `ok` is the only production signal -- healed/broken/needs-funding/err are
    status counters a human reads. Zero providers OK is a real emergency (every
    paid model unreachable), which is why the rule's threshold is 1.
    """
    note = (f"{info.get('ok', 0)} ok, {info.get('healed', 0)} healed, "
            f"{info.get('broken', 0)} broken, "
            f"{info.get('needs_funding', 0)} needs-funding, "
            f"{info.get('err', 0)} err")
    lines = [l for l in (info.get("lines") or []) if l]
    return note + ("; " + "; ".join(lines) if lines else "")


def note_samples():
    """Every note shape this job writes. Built by CALLING build_note (S150)."""
    base = {"ok": 5, "lines": ["local model qwen3.8:27b LOADS and answers (8 s)"]}
    return [
        ("all providers healthy", build_note(base), "productive"),
        ("some healed, some broken",
         build_note({**base, "healed": 1, "broken": 1}), "productive"),
        # THE emergency: no provider answered at all. Never in the ledger on a
        # working day, and the reason this rule's threshold is 1.
        ("no provider is OK at all",
         build_note({"ok": 0, "broken": 5, "lines": []}), "zero"),
    ]


def selftest_save_field() -> int:
    """S300 (T95): save_field must write .age FIRST and keep the RAM symlink.
    Temp files and a throwaway age keypair only -- never a live file (T32)."""
    fails = 0

    def ck(name, cond):
        nonlocal fails
        print(f"  [{'OK ' if cond else 'FAIL'}] save_field: {name}")
        fails += 0 if cond else 1

    # Plain-file layout (a checkout with no .age): the old write, unchanged.
    with tempfile.TemporaryDirectory() as td:
        cp = Path(td) / "credentials.json"
        cp.write_text(json.dumps({"gemini_model": "old", "keep": "k"}))
        save_field("gemini_model", "new", creds_path=cp)
        d = json.loads(cp.read_text())
        ck("no .age -> plain file updated in place",
           d == {"gemini_model": "new", "keep": "k"} and not cp.is_symlink())

    try:
        age = _age_bin()
        keygen = str(Path(age).with_name("age-keygen"))
        assert os.path.exists(keygen)
    except Exception:
        print("  [SKIP] save_field: `age` not installed here -- the .age path was "
              "NOT tested on this machine (it is on CIRRUS and CUMULUS)")
        return fails

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        sec, cfg, ram = td / "secrets", td / "config", td / "ram"
        for x in (sec, cfg, ram):
            x.mkdir()
        subprocess.run([keygen, "-o", str(sec / "age-identity.txt")],
                       capture_output=True, check=True)
        rcp = subprocess.run([keygen, "-y", str(sec / "age-identity.txt")],
                             capture_output=True, check=True).stdout.decode().strip()
        (sec / "age-recipient.txt").write_text(rcp + "\n")
        start = {"gemini_model": "old", "keep": "k"}
        subprocess.run([age, "-e", "-r", rcp, "-o", str(cfg / "credentials.json.age")],
                       input=json.dumps(start).encode(), check=True)
        (ram / "credentials.json").write_text(json.dumps(start))
        link = cfg / "credentials.json"
        link.symlink_to(ram / "credentials.json")

        def dec():
            return json.loads(subprocess.run(
                [age, "-d", "-i", str(sec / "age-identity.txt"),
                 str(cfg / "credentials.json.age")],
                capture_output=True, check=True).stdout)

        save_field("gemini_model", "new", creds_path=link, secrets_dir=sec)
        ck("the .age source of truth holds the new value (survives a rebuild)",
           dec() == {"gemini_model": "new", "keep": "k"})
        ck("the live RAM copy holds it too",
           json.loads((ram / "credentials.json").read_text())["gemini_model"] == "new")
        ck("config/credentials.json is STILL the symlink into RAM",
           link.is_symlink() and link.resolve() == (ram / "credentials.json").resolve())
        ck("no plaintext or temp file left beside the .age",
           sorted(x.name for x in cfg.iterdir()) ==
           ["credentials.json", "credentials.json.age"])

        # No keypair: must RAISE, and must not touch the live copy.
        empty = td / "nosecrets"
        empty.mkdir()
        raised = False
        try:
            save_field("gemini_model", "newer", creds_path=link, secrets_dir=empty)
        except Exception:
            raised = True
        ck("a failed .age write RAISES (never a silent live-only heal)", raised)
        ck("...and leaves the live copy and the .age untouched",
           json.loads((ram / "credentials.json").read_text())["gemini_model"] == "new"
           and dec()["gemini_model"] == "new")
    return fails


def selftest_coverage() -> int:
    """S301: every cloud provider llm_providers can call must be health-checked.
    Kimi was keyed and live on both boxes from S159 to S301 with no daily line,
    because adding a provider meant editing four tables here and nothing said so.
    """
    fails = 0
    cloud = [x for x in L.DEFAULT_ORDER if x in L._KEY_FIELD]

    def ck(name, cond):
        nonlocal fails
        print(f"  [{'OK ' if cond else 'FAIL'}] coverage: {name}")
        fails += 0 if cond else 1

    for name, table in (("MODEL_FIELD", MODEL_FIELD), ("CANDIDATES", CANDIDATES),
                        ("_KEY_FIELD_CLOUD", _KEY_FIELD_CLOUD)):
        missing = [x for x in cloud if x not in table]
        ck(f"every DEFAULT_ORDER provider is in {name}"
           + (f" (missing: {', '.join(missing)})" if missing else ""), not missing)
    ck("_KEY_FIELD_CLOUD names the same key field as llm_providers",
       all(_KEY_FIELD_CLOUD[x] == L._KEY_FIELD[x] for x in cloud if x in _KEY_FIELD_CLOUD))
    nolist = [x for x in _KEY_FIELD_CLOUD if x != "gemini" and x not in _LIST_ENDPOINTS]
    ck("every listed provider has a model-list endpoint (gemini is special-cased)"
       + (f" (missing: {', '.join(nolist)})" if nolist else ""), not nolist)
    return fails


def selftest_delist() -> int:
    """S146. check_configured_model_delisted must FIRE, and must not fire on a
    provider it merely could not reach -- accusing a provider of retiring a model
    because the network blinked is how a check gets muted.

    The live run is not a test: it happened to have two delisted models that
    night. A green run against a healthy fleet proves nothing at all.
    """
    bad = 0

    def ck(name, cond):
        nonlocal bad
        print(f"  {'PASS' if cond else 'FAIL'}  {name}")
        bad += 0 if cond else 1

    real = globals()["_list_cloud_models"]
    creds = {"deepseek_api_key": "x", "deepseek_model": "deepseek-v4-flash"}
    try:
        globals()["_list_cloud_models"] = lambda p, c: {"deepseek-flash", "deepseek-v4-pro"}
        line, notify = check_configured_model_delisted(creds)
        ck("a delisted model FIRES", notify is True)
        ck("...and names it", "deepseek-v4-flash" in line)
        ck("...and shows what the key is offered instead", "deepseek-flash" in line)

        globals()["_list_cloud_models"] = lambda p, c: {"deepseek-v4-flash", "deepseek-flash"}
        line, notify = check_configured_model_delisted(creds)
        ck("a model still offered does NOT fire", notify is False)

        globals()["_list_cloud_models"] = lambda p, c: None
        line, notify = check_configured_model_delisted(creds)
        ck("an UNREACHABLE provider does not fire", notify is False)
        ck("...and says it was unchecked, not that it is fine",
           "unchecked" in line.lower())

        def boom(p, c):
            raise RuntimeError("x")
        globals()["_list_cloud_models"] = boom
        line, notify = check_configured_model_delisted(creds)
        ck("it never raises", isinstance(line, str) and notify is False)
    finally:
        globals()["_list_cloud_models"] = real

    print()
    print("all delist selftests passed" if not bad else f"{bad} FAILED")
    return 1 if bad else 0


def check_cloud_model_releases(creds):
    """(line, should_notify) — has a provider shipped a model we have not seen?

    Buddy, 2026-09-01, after the local half landed: track cloud releases too.

    The rule is deliberately a FACT, not a judgement. "Is this model better than
    ours?" is unanswerable without benchmarking it — and this session twice
    proved rank does not predict fitness for our prompts (a 72B reasoned no
    better than a 14B). So this reports only: **this model id is new to this key
    since we last looked.** Deciding whether to adopt it stays a human call, made
    against the bench suite.

    Two things keep it quiet enough to stay useful:
      * SAME FAMILY ONLY, derived from the model we actually run — `gpt-4.1`
        gives "gpt", so `babbage-002` and `chatgpt-image-latest` never qualify.
        Derived from config, not a hardcoded list, so it follows a re-pin.
      * FIRST RUN SEEDS SILENTLY. Without that, run one reports ~200 "new"
        models across five providers and is switched off the same morning.
    """
    try:
        prev = {}
        try:
            prev = json.loads(CLOUD_MODELS_STATE.read_text())
        except Exception:
            pass
        seen = prev.get("seen") or {}

        fresh, unchecked, seeded, checked = {}, [], [], 0
        for prov in sorted(_KEY_FIELD_CLOUD):
            if not creds.get(_KEY_FIELD_CLOUD[prov]):
                continue
            ids = _list_cloud_models(prov, creds)
            if ids is None:
                unchecked.append(prov)
                continue
            checked += 1
            cur_model = creds.get(MODEL_FIELD.get(prov, ""), "") or ""
            fam = cur_model.split("-")[0].lower()
            rel = sorted(i for i in ids
                         if fam and i.lower().startswith(fam)
                         and not any(n in i.lower() for n in _MODALITY_NOISE))
            if prov not in seen:
                seeded.append(prov)          # baseline only — never notify
            else:
                new = [i for i in rel if i not in seen[prov]]
                if new:
                    fresh[prov] = new
            seen[prov] = rel

        try:
            CLOUD_MODELS_STATE.parent.mkdir(parents=True, exist_ok=True)
            CLOUD_MODELS_STATE.write_text(json.dumps(
                {"seen": seen, "at": datetime.now().strftime("%Y-%m-%d %H:%M")},
                indent=2) + "\n")
        except Exception:
            pass

        parts = ["%d provider(s) checked" % checked]
        if seeded:
            parts.append("baseline seeded for %s (first run — not an alert)"
                         % ", ".join(seeded))
        if fresh:
            parts.append("NEW: " + "; ".join(
                "%s %s" % (p, ", ".join(v[:3])) for p, v in sorted(fresh.items())))
        elif not seeded and checked:
            # `checked` is load-bearing: with every provider unreachable this
            # said "nothing new", which is a claim we had not earned. Silence
            # and agreement must not render the same.
            parts.append("nothing new")
        if unchecked:
            parts.append("%d unchecked (%s)" % (len(unchecked), ", ".join(unchecked)))
        return ("cloud: " + " · ".join(parts), bool(fresh))
    except Exception as e:  # noqa: BLE001 — a drift check must not break the health run
        return ("cloud: release check failed: %s" % type(e).__name__, False)


def main():
    creds = load()
    import knowledge_freshness
    knowledge = knowledge_freshness.audit()
    providers = L.available(creds)
    healthy, healed, broken, errored, needs_funding = [], [], [], [], []
    if knowledge.get('error') or knowledge.get('overdue_or_invalid'):
        errored.append('knowledge-date registry overdue or invalid; current facts require verified sources')

    for p in providers:
        field = MODEL_FIELD.get(p)
        if not field:
            continue
        model = creds.get(field) or ""
        # S91: when the field is unset, `model` is "" and every line below
        # rendered as "healthy: anthropic=" — a check reporting a pass without
        # naming what it inspected (docs/TOOLING-TRAPS.md, the S71 class). It is
        # not cosmetic: with claude_model AND claude_dev_model both empty on
        # CIRRUS, llm_providers._anthropic falls back to its hardcoded
        # "claude-sonnet-5", so the probe was live-testing a model nobody
        # configured and naming neither it nor the fact that it had defaulted.
        # Label the condition instead of hiding it. Deliberately NOT resolving
        # the provider's fallback here: duplicating that logic is how the two
        # copies drift, and pinning a model is a cost decision, not a repair.
        shown = model or "(unset — provider default)"
        try:
            ok, err = test_model(p, creds, model)
        except Exception as e:  # noqa: BLE001 -- a single provider's exception
            # must not crash the whole health run: an uncaught exception here
            # skips every check below AND the job_status.record() at the end,
            # so the run never updates the ledger and the job reads OVERDUE
            # even though every OTHER provider answered fine.
            ok, err = False, f"{type(e).__name__}: {e}"
        if ok:
            healthy.append(f"{p}={shown}")
            continue
        if not MODEL_ERR.search(err):
            # billing/credits exhaustion is distinct from a transient auth/network
            # blip — flag it so Buddy knows to check funding / auto-refill.
            if BILLING_ERR.search(err):
                needs_funding.append(f"{p}={shown}: {err[:140]}")
            else:
                errored.append(f"{p}={shown}: {err[:120]}")   # auth/network — no change
            continue
        # model-availability failure -> try to self-heal
        chosen = None
        for cand in CANDIDATES.get(p, lambda c: [])(creds):
            if cand == model:
                continue
            cok, _ = test_model(p, creds, cand)
            if cok:
                chosen = cand
                break
        if chosen:
            if not DRY:
                try:
                    save_field(field, chosen)
                except Exception as e:   # S300: never report an unpersisted heal
                    broken.append(f"{p}={shown}: found {chosen} but could NOT "
                                  f"persist it ({type(e).__name__}: {str(e)[:80]})")
                    continue
                creds = load()
            healed.append(f"{p}: {model} -> {chosen}")
        else:
            broken.append(f"{p}={shown}: no working replacement found ({err[:80]})")

    runtime_line, runtime_notify = check_local_runtime()
    sl_line, sl_notify = check_serving_link()                     # S349
    models_line, models_notify = check_model_drift()
    cloud_line, cloud_notify = check_cloud_model_releases(creds)
    dl_line, dl_notify = check_configured_model_delisted(creds)   # S146
    local_line, local_notify = check_local_model_loads(creds)     # S137
    fb_line, fb_notify = check_local_fallback_rate(creds)         # S141
    tr_line, tr_notify = check_local_truncation(creds)            # S141
    pe_line, pe_notify = check_paid_empty(creds)                  # S257
    ep_line, ep_notify = check_endpoint_config(creds)             # S141
    dj_line, dj_notify = check_detached_jobs(creds)               # S141
    tn_line, tn_notify = check_tailnet(creds)                     # S173
    cf_line, cf_notify = check_cloudflared()                      # S510
    pk_line, pk_notify = check_package_backlog()                  # S510
    ma_line, ma_notify = check_mail_auth(creds)                   # S576

    stamp = f"{node_name()} {datetime.now():%Y-%m-%d %H:%M}"
    print(f"[{stamp}] model-health {'(dry-run)' if DRY else ''}")
    print('  knowledge: ' + json.dumps(knowledge, sort_keys=True))
    print(f"  local:   {local_line}")
    print(f"  spend:   {fb_line}")
    print(f"  cutoff:  {tr_line}")
    print(f"  empty:   {pe_line}")
    print(f"  engine:  {ep_line}")
    print(f"  detach:  {dj_line}")
    print(f"  tailnet: {tn_line}")
    print(f"  runtime: {runtime_line}")
    print(f"  tunnel:  {cf_line}")
    print(f"  pkgs:    {pk_line}")
    print(f"  mailauth: {ma_line}")
    if sl_line:
        print(f"  servebin: {sl_line}")
    print(f"  {models_line}")
    print(f"  {dl_line}")
    print(f"  {cloud_line}")
    for label, items in (("healthy", healthy), ("healed", healed),
                         ("broken", broken), ("needs_funding", needs_funding),
                         ("errored", errored)):
        for it in items:
            print(f"  {label}: {it}")

    # Notify only when something needs attention or changed.
    if (healed or broken or errored or needs_funding or runtime_notify or models_notify
            or cloud_notify or local_notify or fb_notify or tr_notify or pe_notify
            or ep_notify or dj_notify or dl_notify or tn_notify or sl_notify
            or cf_notify or pk_notify or ma_notify):
        lines = [f"🩺 *{node_name()} model-health*"]
        if ma_notify:
            # First: while it stands, every client send may be bouncing.
            lines += ["*MAIL SETUP for our sending domain needs attention:*",
                      f"• {ma_line}",
                      "_Missing or malformed means receivers such as Outlook "
                      "reject our mail; told every morning until fixed. A record "
                      "that changed but still parses is told once. Records live "
                      "in Squarespace DNS (account cumulus at cumulustask.com); "
                      "the right values are in docs/OPEN-ITEMS.md section 1e._"]
        if local_notify:
            # First, because it is the one that costs money every hour it stands.
            lines += ["*LOCAL MODEL CANNOT LOAD — every local call is going to the paid model:*",
                      f"• {local_line}",
                      "_Told EVERY run until it loads: this is an outage, not drift. "
                      "On CIRRUS the fix was the runner's cirrus-ollama-upgrade "
                      "(args.mode=apply); on CUMULUS check `ollama ps` / the unit._"]
        if sl_notify:
            # S349. The load alarm says WHAT (cannot load); this says WHY,
            # which is what made the last repair an hour of forensics.
            lines += ["*THE SERVING CLI IS NOT THE FULL RUNTIME:*",
                      f"• {sl_line}",
                      "_The daemon launches /usr/local/bin/ollama; a link into "
                      "an app bundle is the 2026-09-29 shape — server up, "
                      "/api/tags fine, every configured-model load 500s. "
                      "Restore the link into /usr/local/ollama-* and restart "
                      "the serve unit (runner cirrus-ollama-upgrade "
                      "args.mode=apply does both)._"]
        if fb_notify:
            # S141. The model may LOAD perfectly and still not be getting the
            # work -- a fallback chain that never recovers, a budget that
            # truncates its reply, a config pointing elsewhere. That is
            # invisible to every other check here and shows up only as spend.
            lines += ["*WORK IS GOING TO A PAID MODEL that should be local:*",
                      f"• {fb_line}",
                      "_Read `runner llm-spend-report` for the per-task rows. "
                      "'ALL n call(s) went PAID' means the local path is not "
                      "being used at all -- the S137 shape._"]
        if tr_notify:
            lines += ["*WE CUT OUR OWN LOCAL MODEL OFF mid-reply:*",
                      f"• {tr_line}",
                      "_A truncated local reply is unparseable, so the job "
                      "escalates and PAYS for the same question. Raise that "
                      "call's max_tokens -- a reasoning model spends its budget "
                      "thinking before it writes anything (S141, 44b31fe)._"]
        if pe_notify:
            lines += ["*A PAID MODEL RETURNED NOTHING (billed, empty):*",
                      f"• {pe_line}",
                      "_Its reasoning used the whole max_tokens before writing a "
                      "word. Councils hide this by falling back to one member. "
                      "Check `anthropic_effort` (S256: max -> high fixed it) or "
                      "raise that task's max_tokens._"]
        if ep_notify:
            lines += ["*THE ENGINE IS NOT RUNNING WHAT WE ASKED FOR:*",
                      f"• {ep_line}",
                      "_Every request still succeeds, which is why nothing else "
                      "catches this. Compare `~/tp2fp8/serve-tp2.sh` with the "
                      "boot log: `journalctl --user -u vllm-tp2 --since \"$(systemctl "
                      "--user show vllm-tp2 -p ActiveEnterTimestamp --value)\"`._"]
        if dj_notify:
            lines += ["*A DETACHED JOB IS UNACCOUNTED FOR:*",
                      f"• {dj_line}",
                      "_'NEVER FINISHED' means the process is gone and no exit "
                      "code was written — the S140 shape, where a dropped ssh "
                      "left a 0-byte summary and nothing said so. Logs are "
                      "beside the marker in ~/.cowork-detached/._"]
        if healed:
            lines += ["*auto-healed:*"] + [f"• {h}" for h in healed]
        if needs_funding:
            lines += ["*💳 NEEDS FUNDING — check auto-refill:*"] + \
                     [f"• {n}" for n in needs_funding] + \
                     ["_These accounts appear out of credits. Auto-refill/auto-recharge "
                      "is a per-provider billing setting I can't toggle remotely — log in "
                      "and I'll walk you through turning it on so this doesn't recur._"]
        if broken:
            lines += ["*BROKEN (needs you):*"] + [f"• {b}" for b in broken]
        if errored:
            lines += ["*errors (no change):*"] + [f"• {e}" for e in errored]
        if dl_notify:
            lines += ["*a model we RUN is no longer offered by its provider:*",
                      f"• {dl_line}",
                      "_It may still answer right up until the provider pulls it — "
                      "that is why 'healthy' does not cover this. Re-pin before the "
                      "cutoff, not after._"]
        if cloud_notify:
            lines += ["*a provider shipped a model we have not seen:*", f"• {cloud_line}",
                      "_Reported as a FACT, not a recommendation — whether it beats "
                      "what we run is a bench question. Told once per new id._"]
        if models_notify:
            lines += ["*local model(s) behind the registry:*", f"• {models_line}",
                      "_`ollama pull <tag>` refreshes one. Told once per new "
                      "upstream build, not daily._"]
        if runtime_notify:
            lines += ["*local runtime is behind:*", f"• {runtime_line}",
                      "_Report only — upgrading the runtime that serves the digest "
                      "is a decision, not a self-heal. You are told once per new "
                      "upstream release, not daily._"]
        if cf_notify:
            lines += ["*the Cloudflare tunnel connector is behind:*", f"• {cf_line}",
                      "_Every route into this box rides it. Upgrade with the same "
                      "package manager it came from (brew on CIRRUS; the GitHub "
                      ".deb on cumulus1), then restart it over the OTHER box's "
                      "tunnel. Told per new release, and weekly while behind._"]
        if pk_notify:
            lines += ["*OS package updates are waiting:*", f"• {pk_line}",
                      "_Report only — kernel/driver updates need a planned window "
                      "and a job check afterwards. Reminded weekly while pending._"]
        tg("\n".join(lines))

    # Run-status ledger (best-effort).
    try:
        import job_status
        note = build_note({"ok": len(healthy), "healed": len(healed),
                           "broken": len(broken), "needs_funding": len(needs_funding),
                           "err": len(errored),
                           "lines": [local_line, runtime_line, cf_line, pk_line,
                                     ma_line, models_line, cloud_line]})
        job_status.record("modelhealth",
                          ok=(not broken and not errored and not needs_funding
                              and not local_notify),
                          note=note)
    except Exception:
        pass

    sys.exit(1 if (broken or errored or needs_funding or local_notify) else 0)


def _selftest_runtime(ck):
    """S91 — the drift comparator and the once-per-release notify rule."""
    ck("a newer installed version is not 'behind'",
       _ver_tuple("0.33.2") >= _ver_tuple("0.24.0"))
    ck("0.24.0 IS behind 0.33.2 (the real case)",
       _ver_tuple("0.24.0") < _ver_tuple("0.33.2"))
    ck("equal versions are current", _ver_tuple("1.2.3") >= _ver_tuple("1.2.3"))
    # 9 vs 10 must not compare as strings, or "0.9.0" reads as newer than "0.10.0".
    ck("version compare is NUMERIC, not lexical",
       _ver_tuple("0.9.0") < _ver_tuple("0.10.0"))
    ck("a short version still parses", _ver_tuple("1") == (1, 0, 0))
    ck("junk does not raise", _ver_tuple("not.a.version") == (0, 0, 0))

    # The unreachable-API case must NOT read as "up to date". A silent zero here
    # is the exact failure this file exists to catch, one layer down.
    import tempfile as _tf
    global RUNTIME_STATE
    _saved_state, _saved_latest = RUNTIME_STATE, globals()["_latest_ollama"]
    _saved_installed = globals()["_installed_ollama"]
    with _tf.TemporaryDirectory() as td:
        RUNTIME_STATE = Path(td) / "runtime-drift.json"
        try:
            globals()["_installed_ollama"] = lambda: "0.24.0"
            globals()["_latest_ollama"] = lambda: ""
            line, notify = check_local_runtime()
            ck("an unreachable release API says UNKNOWN, not 'current'",
               "UNKNOWN" in line and not notify)

            globals()["_latest_ollama"] = lambda: "0.33.2"
            line, notify = check_local_runtime()
            ck("being behind is reported AND notified the first time",
               "BEHIND" in line and notify)
            line, notify = check_local_runtime()
            ck("  ...but NOT notified again for the same release (no daily nagging)",
               "BEHIND" in line and not notify)

            globals()["_latest_ollama"] = lambda: "0.34.0"
            line, notify = check_local_runtime()
            ck("  ...and IS notified again when a NEW release appears", notify)

            globals()["_installed_ollama"] = lambda: "0.34.0"
            line, notify = check_local_runtime()
            ck("once upgraded it reports current and stops notifying",
               "current" in line and not notify)

            globals()["_installed_ollama"] = lambda: ""
            line, notify = check_local_runtime()
            ck("a missing ollama is said out loud, not skipped",
               "NOT INSTALLED" in line and not notify)
        finally:
            RUNTIME_STATE = _saved_state
            globals()["_latest_ollama"] = _saved_latest
            globals()["_installed_ollama"] = _saved_installed


def _selftest_serve_link(ck):
    """S349 — the serving-CLI link check. Uses real temp dirs and symlinks so
    the resolution path (realpath, not lstat) is what is actually tested."""
    import tempfile as _tf
    global SERVE_LINK_STATE
    _saved_state = SERVE_LINK_STATE
    with _tf.TemporaryDirectory() as td:
        SERVE_LINK_STATE = Path(td, "logs") / "serve-link.json"
        try:
            # A box without the full-runtime layout (CUMULUS): silent, always.
            line, notify = check_serving_link(
                link=Path(td, "no-such", "ollama"),
                runtime_glob=str(Path(td, "runtimes", "*")))
            ck("a box without a /usr/local/ollama-* layout stays silent",
               line == "" and not notify)

            rtree = Path(td, "runtimes", "ollama-0.33.3")
            rtree.mkdir(parents=True)
            real = rtree / "ollama"
            real.write_text("#runtime")
            bin = Path(td, "bin")
            bin.mkdir()
            link = bin / "ollama"

            ok_target = str(real)
            app_dir = Path(td, "Ollama.app", "Contents", "Resources")
            app_dir.mkdir(parents=True)
            app_bin = app_dir / "ollama"
            app_bin.write_text("#app bundle")
            app_target = str(app_bin)

            link.symlink_to(ok_target)
            line, notify = check_serving_link(
                link=link, runtime_glob=str(rtree.parent / "*"))
            ck("a link into the full runtime is silent", line == "" and not notify)

            link.unlink()
            link.symlink_to(app_target)
            line, notify = check_serving_link(
                link=link, runtime_glob=str(rtree.parent / "ollama-*"))
            ck("an app-bundle repoint IS said out loud AND notified (S349 case)",
               "Ollama.app" in line and "NOT a" in line and notify)
            line, notify = check_serving_link(
                link=link, runtime_glob=str(rtree.parent / "ollama-*"))
            ck("  ...but NOT notified again for the same target (event, not standing)",
               line != "" and not notify)

            link.unlink()
            link.symlink_to(ok_target)
            line, notify = check_serving_link(
                link=link, runtime_glob=str(rtree.parent / "ollama-*"))
            ck("once restored it reads silent, and clears the event state",
               line == "" and not notify and not SERVE_LINK_STATE.exists())

            link.unlink()
            link.symlink_to(app_target)  # SAME target as the first regression
            line, notify = check_serving_link(
                link=link, runtime_glob=str(rtree.parent / "ollama-*"))
            ck("a repeat regression after a repair re-notifies (state was cleared)",
               "Ollama.app" in line and notify)

            line, notify = check_serving_link(
                link=Path(td, "bin", "gone-ollama"),
                runtime_glob=str(rtree.parent / "ollama-*"))
            ck("a MISSING serving link is said out loud as a NEW event",
               "MISSING" in line and notify)
        finally:
            SERVE_LINK_STATE = _saved_state


def _selftest_local_load(ck):
    """S137 — the load probe. urllib is swapped for a fake the same way the S94
    drift test does it, EXCEPT `error` stays the real urllib.error so the
    function's `except urllib.error.HTTPError` still matches the class the fake
    raises. Each outcome is paired with its inverse: a probe that always says
    LOADS, or always FAILS, cannot pass all four."""
    import io as _io
    import types as _types
    _real_urllib = globals()["urllib"]

    class _Resp:
        def read(self): return b'{"choices":[{"message":{"content":"OK"}}]}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _fake(urlopen):
        return _types.SimpleNamespace(
            request=_types.SimpleNamespace(urlopen=urlopen, Request=lambda *a, **k: None),
            error=_real_urllib.error)

    _creds = {"ollama_url": "http://o:11434", "ollama_model": "qwen3.8:27b"}
    try:
        globals()["urllib"] = _fake(lambda *a, **k: _Resp())
        line, notify = check_local_model_loads(_creds)
        ck("a 200 from the configured model reads LOADS and does not notify",
           "LOADS" in line and "qwen3.8:27b" in line and not notify)

        def _500(*a, **k):
            raise _real_urllib.error.HTTPError(
                "http://o", 500, "Internal Server Error", {},
                _io.BytesIO(b'{"error":{"message":"unable to load model: /blobs/sha256-f5f1"}}'))
        globals()["urllib"] = _fake(_500)
        line, notify = check_local_model_loads(_creds)
        ck("an HTTP 500 reads FAILS TO LOAD, quotes the server's reason, and NOTIFIES "
           "(the CIRRUS 2026-09-05..08 case)",
           "FAILS TO LOAD" in line and "500" in line and "unable to load model" in line and notify)

        def _timeout(*a, **k):
            raise TimeoutError("timed out")
        globals()["urllib"] = _fake(_timeout)
        line, notify = check_local_model_loads(_creds)
        ck("a timeout reads FAILS TO LOAD and notifies (not serving is not serving)",
           "FAILS TO LOAD" in line and "TimeoutError" in line and notify)

        line, notify = check_local_model_loads({})
        ck("a box with no ollama_url is 'not configured' -- reported, not alarmed",
           "not configured" in line and not notify)
    finally:
        globals()["urllib"] = _real_urllib


def _selftest_fallback(ck):
    """S141 — the local->paid fallback alert (watcher audit item 1).

    Every shape is exercised, including the S137 outage replayed: a task whose
    calls ALL went to a paid provider. That one fires at any sample size on
    purpose -- it is an absence, not a rate, and waiting for a quorum is how
    three days went by.
    """
    def rows(task, local=0, paid=0, lp="vllm", pp="anthropic"):
        return ([{"task": task, "provider": lp}] * local
                + [{"task": task, "provider": pp}] * paid)

    def verdict(rws):
        return fallback_verdict(rws)

    _, n = verdict(rows("intake:promise_detect", local=0, paid=12))
    ck("fallback: S137 replayed (every call billed, none local) ALERTS", n is True)
    line, n = verdict(rows("intake:promise_detect", local=0, paid=1))
    ck("fallback: ...and it alerts on a ONE-row sample too, being an absence",
       n is True and "ALL 1 call(s) went PAID" in line)
    _, n = verdict(rows("halftime_catalogue", local=49, paid=0))
    ck("fallback: an all-local day is quiet", n is False)
    line, n = verdict(rows("halftime_catalogue", local=30, paid=20))
    ck("fallback: a graded breach on a real sample alerts",
       n is True and "over its 10% threshold" in line)
    _, n = verdict(rows("halftime_catalogue", local=2, paid=1))
    ck("fallback: 1-of-3 paid is noise, not an alarm (T9)", n is False)
    _, n = verdict([])
    ck("fallback: a task that did not run is silent, not a failure", n is False)
    _, n = verdict(rows("business-idea-gate:council", local=0, paid=58))
    ck("fallback: a council task is cloud BY DESIGN and is never flagged",
       n is False)
    # S707: the 12-03 shape. The HOA screen's local calls and its paid council
    # carry different task names; the renewal's local HOA probes do not count.
    hoa_probe = [{"task": "hoa-leads:screen-local", "provider": "vllm",
                  "session_id": "renewal-hoa"}] * 2
    line, n = verdict(hoa_probe + rows("hoa-leads", paid=1, pp="kimi"))
    ck("fallback: an HOA night screened only by the paid council ALERTS",
       n is True and "hoa-leads: ALL 1 call(s) went PAID" in line)
    line, n = verdict(hoa_probe + rows("hoa-leads:screen-local", local=2))
    ck("fallback: an HOA night screened locally is quiet and counted as hoa-leads",
       n is False and "hoa-leads 0/2 paid" in line)
    line, n = verdict(hoa_probe + rows("hoa-leads:screen-local", local=5)
                      + rows("hoa-leads", paid=1, pp="kimi"))
    ck("fallback: failed local attempts and earlier probes cannot hide HOA paid fallback",
       n is True and "hoa-leads: paid fallback used" in line)
    line, n = verdict(hoa_probe + [{"task": "hoa-leads", "provider": "kimi",
                                  "session_id": "renewal-fixture"}])
    ck("fallback: HOA renewal-only traffic stays silent", n is False)
    line, n = verdict(rows("halftime_routing", local=20, paid=0, lp="ollama"))
    ck("fallback: ollama counts as LOCAL, not paid",
       n is False and "0/20 paid" in line)
    # The quiet line must still carry the NUMBER -- a check whose healthy output
    # says nothing gives you no baseline to tighten against later.
    line, _ = verdict(rows("halftime_catalogue", local=45, paid=4))
    ck("fallback: the quiet line still reports the observed rate",
       "4/49 paid" in line and "8%" in line)

    # S578: the 10-31..11-07 shape. The daily renewal re-qualifies the approved
    # paid providers (3 synthetic fixtures each) under the production task name.
    def probe(task, provider, stamp="20261107-0440"):
        return {"task": task, "provider": provider,
                "session_id": f"renewal-{stamp}-{provider}"}
    _renew = ([probe("intake:promise_detect", "anthropic")] * 3
              + [probe("intake:promise_detect", "kimi")] * 3)
    line, n = verdict(_renew)
    ck("fallback: renewal probes alone (no real intake call) are SILENT, "
       "not 'ALL 6 went PAID'",
       n is False and "ALL" not in line and "6 renewal probe" in line)
    _prod = [{"task": "intake:promise_detect", "provider": "vllm",
              "session_id": "intake:promise_detect"}]
    line, n = verdict(_renew + _prod)
    ck("fallback: renewal probes + one local intake call reads 0/1 paid",
       n is False and "intake:promise_detect 0/1 paid" in line)
    _paid = [{"task": "intake:promise_detect", "provider": "anthropic",
              "session_id": "intake:promise_detect"}]
    line, n = verdict(_renew + _paid)
    ck("fallback: ...but a REAL intake call that went paid still ALERTS "
       "beside the probes (the inverse)",
       n is True and "ALL 1 call(s) went PAID" in line)
    _, n = verdict([dict(r, session_id="intake-renewal-x") for r in _paid])
    ck("fallback: only the renewal- PREFIX marks a probe, not the word anywhere",
       n is True)


def _selftest_truncation(ck):
    """S141 — the cut-off-local-reply alert."""
    def r(prov, task="halftime_catalogue"):
        return {"provider": prov, "task": task, "at": "x"}
    line, n = truncation_verdict([])
    ck("truncation: a day with no cut-off replies is quiet", n is False)
    line, n = truncation_verdict([r("vllm"), r("vllm"), r("ollama")])
    ck("truncation: ANY local cut-off alerts -- there is no safe allowance",
       n is True and "3 LOCAL" in line)
    line, n = truncation_verdict([r("vllm")])
    ck("truncation: even ONE alerts, and names the task",
       n is True and "halftime_catalogue" in line)
    line, n = truncation_verdict([r("anthropic"), r("openai")])
    ck("truncation: a PAID model hitting its cap is NOT this alert's business",
       n is False)
    # S257 -- the paid EMPTY reply: the case the rule above deliberately skips.
    def e(prov, empty, task="alopecia-brief"):
        return {"provider": prov, "task": task, "at": "x", "empty": empty}
    line, n = paid_empty_verdict([])
    ck("empty: a day with no empty paid replies is quiet", n is False)
    line, n = paid_empty_verdict([e("anthropic", True)])
    ck("empty: ONE empty paid reply alerts and names task + provider",
       n is True and "alopecia-brief [anthropic]" in line)
    line, n = paid_empty_verdict([e("anthropic", False), r("openai")])
    ck("empty: a trimmed-but-not-empty paid reply does NOT alert", n is False)
    line, n = paid_empty_verdict([r("anthropic"), r("anthropic")])
    ck("empty: pre-S257 rows (no flag) never fire -- no backlog alarm", n is False)
    line, n = paid_empty_verdict([e("vllm", True)])
    ck("empty: a LOCAL empty reply is truncation_verdict's job, not this one",
       n is False)


def _selftest_nag(ck):
    """S141 — a standing drift condition speaks, holds, then speaks again."""
    import tempfile, json as _j
    from pathlib import Path as _P
    _g = globals()
    sv_state, sv_inst, sv_latest = (_g["RUNTIME_STATE"], _g["_installed_ollama"],
                                    _g["_latest_ollama"])
    d = _P(tempfile.mkdtemp())
    try:
        _g["RUNTIME_STATE"] = d / "runtime-drift.json"       # T32: never live
        _g["_installed_ollama"] = lambda: "0.24.0"
        _g["_latest_ollama"] = lambda: "0.33.3"

        line, n = check_local_runtime()
        ck("nag: a newly-seen release notifies", n is True and "BEHIND" in line)
        line, n = check_local_runtime()
        ck("nag: the very next run is QUIET -- daily repetition is what mutes "
           "a channel", n is False)

        # ...but a week later it is still true, and silence would be amnesia.
        st = _j.loads((d / "runtime-drift.json").read_text())
        old = (datetime.now() - timedelta(days=RUNTIME_NAG_DAYS + 1))
        st["at"] = old.strftime("%Y-%m-%d %H:%M")
        st["first_seen"] = old.strftime("%Y-%m-%d")
        (d / "runtime-drift.json").write_text(_j.dumps(st))
        line, n = check_local_runtime()
        ck("nag: after the hold it speaks again", n is True)
        ck("nag: ...and says HOW LONG it has been standing",
           "still behind after" in line)

        # A box that is current says nothing at all.
        _g["_installed_ollama"] = lambda: "0.33.3"
        line, n = check_local_runtime()
        ck("nag: an up-to-date box is silent", n is False and "current" in line)

        # An unreachable release API is a MISSING measurement, not 'current'.
        _g["_installed_ollama"] = lambda: "0.24.0"
        _g["_latest_ollama"] = lambda: None
        line, n = check_local_runtime()
        ck("nag: an unreachable release API says UNKNOWN, never 'up to date'",
           "UNKNOWN" in line)
    finally:
        _g["RUNTIME_STATE"], _g["_installed_ollama"], _g["_latest_ollama"] = (
            sv_state, sv_inst, sv_latest)


def _selftest_cloudflared(ck):
    """S510 — the connector that was four months behind with nothing watching."""
    import tempfile, json as _j
    from pathlib import Path as _P
    _g = globals()
    names = ("CLOUDFLARED_STATE", "CLOUDFLARED_UPDATE_STATE", "_running_cloudflared",
             "_installed_cloudflared", "_latest_cloudflared")
    saved = {k: _g[k] for k in names}
    d = _P(tempfile.mkdtemp())
    try:
        _g["CLOUDFLARED_STATE"] = d / "cf.json"                # T32: never live
        _g["CLOUDFLARED_UPDATE_STATE"] = d / "cf-update.json"
        ck("cf: 2026.9.1 is BEHIND 2026.10.4 (numeric, not lexical)",
           _ver_tuple("2026.9.1") < _ver_tuple("2026.10.4"))
        _g["_running_cloudflared"] = lambda: "2026.6.1"
        _g["_installed_cloudflared"] = lambda: "2026.6.1"
        _g["_latest_cloudflared"] = lambda: "2026.10.4"
        line, n = check_cloudflared()
        ck("cf: the real S510 case is BEHIND and notifies", n and "BEHIND" in line)
        line, n = check_cloudflared()
        ck("cf: ...and is quiet on the next run", not n and "BEHIND" in line)
        ck("cf: a box the auto-update never ran on says so", "never run" in line)
        (d / "cf-update.json").write_text(_j.dumps(
            {"at": "2026-10-28T02:40:05", "result": "rolled-back",
             "detail": "connector shows version=2026.10.4 ready=0 new_id=True"}))
        line, n = check_cloudflared()
        ck("cf: a rolled-back auto-update shows in the drift line",
           "BEHIND" in line and "rolled-back" in line)

        _g["_installed_cloudflared"] = lambda: "2026.10.4"
        line, n = check_cloudflared()
        ck("cf: an upgraded binary under an OLD process is still BEHIND, and "
           "says restart", "BEHIND" in line and "restart" in line)

        _g["_running_cloudflared"] = lambda: "2026.10.4"
        line, n = check_cloudflared()
        ck("cf: a current running connector is silent", not n and "current" in line)

        _g["_running_cloudflared"] = lambda: ""
        line, n = check_cloudflared()
        ck("cf: an unreadable running version says what it DID inspect",
           "UNREADABLE" in line and "binary" in line)

        _g["_latest_cloudflared"] = lambda: ""
        line, n = check_cloudflared()
        ck("cf: an unreachable release API says UNKNOWN, never 'current'",
           "UNKNOWN" in line and not n)

        _g["_installed_cloudflared"] = lambda: ""
        line, n = check_cloudflared()
        ck("cf: no cloudflared at all is said, not skipped",
           "not installed" in line and not n)
    finally:
        _g.update(saved)


def _selftest_packages(ck):
    """S510 — OS updates, and lists that silently stopped refreshing."""
    import tempfile, json as _j
    from pathlib import Path as _P
    _g = globals()
    saved = _g["PACKAGE_STATE"]
    d = _P(tempfile.mkdtemp())
    apt = lambda pend, sec, age: {"tool": "apt", "pending": pend, "security": sec,
                                  "lists_age": age}
    try:
        _g["PACKAGE_STATE"] = d / "pk.json"                    # T32: never live
        line, n = check_package_backlog(apt(["openssl", "x"], ["openssl"], 0))
        ck("pkgs: a pending SECURITY update notifies", n and "1 security" in line)
        line, n = check_package_backlog(apt(["openssl", "x"], ["openssl"], 0))
        ck("pkgs: ...and holds the next day (no daily nagging)", not n)
        st = _j.loads((d / "pk.json").read_text())
        old = datetime.now() - timedelta(days=RUNTIME_NAG_DAYS + 1)
        st["at"], st["first_seen"] = old.strftime("%Y-%m-%d %H:%M"), old.strftime("%Y-%m-%d")
        (d / "pk.json").write_text(_j.dumps(st))
        line, n = check_package_backlog(apt(["openssl"], ["openssl"], 0))
        ck("pkgs: a week later it speaks again, with the age",
           n and "still pending after" in line)

        (d / "pk.json").unlink()
        line, n = check_package_backlog(apt(["x"], [], 1))
        ck("pkgs: non-security only, fresh lists -> quiet",
           not n and "nothing needs attention" in line)
        line, n = check_package_backlog(apt([], [], 56))
        ck("pkgs: STALE lists notify even at zero pending -- the S510 shape, "
           "where a dead apt-daily made the backlog look small", n and "STALE" in line)
        (d / "pk.json").unlink()
        line, n = check_package_backlog(apt([], [], None))
        ck("pkgs: an unknown refresh time is not 'up to date'", n and "UNKNOWN" in line)

        (d / "pk.json").unlink()
        line, n = check_package_backlog({"tool": "brew", "pending": [], "security": None,
                                         "lists_age": None})
        ck("pkgs: brew with nothing outdated is quiet", not n)
        line, n = check_package_backlog({"tool": "brew", "pending": ["ca-certificates"],
                                         "security": None, "lists_age": None})
        ck("pkgs: brew outdated notifies and NAMES the package",
           n and "ca-certificates" in line)
        line, n = check_package_backlog({"tool": "brew"})
        ck("pkgs: a malformed reading never raises", "failed" in line and not n)
    finally:
        _g["PACKAGE_STATE"] = saved


def _selftest_endpoint_config(ck):
    """S141 — the endpoint must be judged on what the ENGINE resolved."""
    REAL = ("INFO [cuda.py:486] Using FLASHINFER attention backend out of "
            "potential backends: ['FLASHINFER', 'TRITON_ATTN']\n"
            "INFO [flashinfer.py:907] FlashInfer resolved query dtypes: "
            "prefill=torch.bfloat16, decode=torch.bfloat16, decode_backend=xqa, "
            "kv_cache_dtype=torch.float8_e4m3fn, arch=sm121\n"
            "INFO [kv_cache_utils.py:1869] GPU KV cache size: 588,913 tokens, "
            "Maximum concurrency for 32,768 tokens per request: 17.97x\n")
    f = parse_endpoint_boot(REAL)
    ck("endpoint: the real 2026-09-08 boot log parses",
       f["backend"] == "FLASHINFER" and "float8" in f["kv_cache_dtype"]
       and f["kv_tokens"] == 588913)
    ck("endpoint: ...and the alternatives it could have picked are captured",
       "TRITON_ATTN" in f["alternatives"])
    line, n = endpoint_config_verdict(f)
    ck("endpoint: a correctly-resolved engine is quiet", n is False
       and "as configured" in line)

    # The silent fallback this check exists for: everything still serves.
    drift = REAL.replace("Using FLASHINFER attention", "Using TRITON_ATTN attention")
    line, n = endpoint_config_verdict(parse_endpoint_boot(drift))
    ck("endpoint: a silent backend fallback is CAUGHT", n is True
       and "TRITON_ATTN" in line)
    ck("endpoint: ...and says the benchmarks no longer apply",
       "benchmarks no longer apply" in line)

    # KVDTYPE quietly back to auto -- the S138 rollback lever, applied by accident.
    drift2 = REAL.replace("kv_cache_dtype=torch.float8_e4m3fn",
                          "kv_cache_dtype=torch.bfloat16")
    line, n = endpoint_config_verdict(parse_endpoint_boot(drift2))
    ck("endpoint: a KV cache silently back on bf16 is CAUGHT",
       n is True and "not float8" in line)

    # T76: nothing parsed is a MISSING measurement, not a clean bill.
    line, n = endpoint_config_verdict(parse_endpoint_boot("nothing useful here"))
    ck("endpoint: an unreadable boot log ALERTS, never reads as fine",
       n is True and "UNREADABLE" in line)
    line, n = endpoint_config_verdict(None)
    ck("endpoint: a box with no endpoint is silent, not a failure", n is False)


def selftest():
    """Offline: verify error classification routes correctly."""
    cases = [
        # (sample provider error text, expect_model_heal, expect_needs_funding)
        ("HTTP 404: model_not_found: claude-x is not found", True, False),
        ("HTTP 400: model 'gpt-x' has been deprecated", True, False),
        ("HTTP 429: You exceeded your current quota, please check your billing", False, True),
        ("HTTP 402: insufficient_quota", False, True),
        ("error: Your credit balance is too low to access the API", False, True),
        ("xAI 403: no credits — add funds to continue", False, True),
        ("HTTP 401: invalid x-api-key", False, False),          # auth -> plain error
        ("read operation timed out", False, False),             # network -> plain error
        # S75: an empty reply is a plain error, NOT a model swap and NOT a
        # funding problem. Swapping models would be wrong (the model works, the
        # budget was too small) and the old code emitted "" here, which showed
        # up as a failure with no reason at all.
        ("empty response at max_tokens=64 — the call succeeded but the model "
         "emitted no text", False, False),
    ]
    fails = 0
    for txt, exp_model, exp_fund in cases:
        m = bool(MODEL_ERR.search(txt))
        f = bool(BILLING_ERR.search(txt)) and not m
        ok = (m == exp_model) and (f == exp_fund)
        print(f"  [{'OK ' if ok else 'FAIL'}] model={m} funding={f} :: {txt[:50]}")
        fails += 0 if ok else 1
    # S91 — the local-runtime drift check rides along here.
    def ck(name, cond):
        nonlocal fails
        print(f"  [{'OK ' if cond else 'FAIL'}] {name}")
        fails += 0 if cond else 1

    # A one-off socket reset is not enough evidence to fail a provider; a
    # second reset is. Auth errors are never retried.
    old_call, old_sleep = L.call, time.sleep
    try:
        time.sleep = lambda _: None
        attempts = []
        def once_then_ok(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise L.ProviderError("[Errno 54] Connection reset by peer")
            return "OK"
        L.call = once_then_ok
        ck("one socket reset recovers without a false provider alert",
           test_model("openai", {}, "gpt-4.1") == (True, "") and len(attempts) == 2)
        attempts.clear()
        def always_reset(*args, **kwargs):
            attempts.append(1)
            raise L.ProviderError("[Errno 54] Connection reset by peer")
        L.call = always_reset
        ok, err = test_model("openai", {}, "gpt-4.1")
        ck("two socket resets still fail the provider",
           not ok and "Connection reset" in err and len(attempts) == 2)
        attempts.clear()
        def bad_key(*args, **kwargs):
            attempts.append(1)
            raise L.ProviderError("HTTP 401: invalid key")
        L.call = bad_key
        ck("authentication failure is never retried",
           not test_model("openai", {}, "gpt-4.1")[0] and len(attempts) == 1)
    finally:
        L.call, time.sleep = old_call, old_sleep

    # S232 — node_name() now delegates to node_info.node_name() instead of
    # keeping its own copy of the TARGET_ENV lookup (a second copy of that
    # exact lookup, out of sync with its own service's env var, is what
    # mislabelled a real client email as CIRRUS this session). Verify the
    # delegation actually resolves both ways, not just that it doesn't crash.
    _orig_target_env = os.environ.get("TARGET_ENV")
    try:
        os.environ["TARGET_ENV"] = "beta"
        ck("node_name(): TARGET_ENV=beta resolves to CUMULUS via node_info",
           node_name() == "CUMULUS")
        os.environ.pop("TARGET_ENV", None)
        ck("node_name(): unset TARGET_ENV falls back to CIRRUS",
           node_name() == "CIRRUS")
    finally:
        if _orig_target_env is None:
            os.environ.pop("TARGET_ENV", None)
        else:
            os.environ["TARGET_ENV"] = _orig_target_env

    _selftest_runtime(ck)
    _selftest_serve_link(ck)     # S349: does the serving CLI point at the runtime?
    _selftest_local_load(ck)     # S137: does the configured local model LOAD?
    _selftest_fallback(ck)       # S141: is the WORK actually going there?
    _selftest_truncation(ck)     # S141: did WE cut the local model off?
    _selftest_nag(ck)            # S141: does a standing condition keep speaking?
    _selftest_cloudflared(ck)    # S510: is the tunnel connector current?
    _selftest_packages(ck)       # S510: are OS updates (and their lists) current?
    _selftest_endpoint_config(ck)  # S141: did the engine resolve what we asked?

    # ── S92: the self-heal must not undo a human's tier decision ─────────────
    _MODELS = ["gemini-2.5-flash", "gemini-flash-latest", "gemini-2.0-flash",
               "gemini-2.5-pro", "gemini-pro-latest", "gemini-3.1-pro-preview",
               "gemini-3-pro-image", "text-embedding-004"]

    def _cands(current):
        # Patch THIS module's global, not `import model_health`'s. Run as
        # __main__ that import yields a SECOND module object, so patching it
        # leaves the _get these functions actually call untouched — the test
        # would then hit the live API and quietly prove nothing.
        saved = globals()["_get"]
        globals()["_get"] = lambda url: {"models": [
            {"name": "models/" + m, "supportedGenerationMethods": ["generateContent"]}
            for m in _MODELS]}
        try:
            return candidates_gemini({"gemini_api_key": "x", "gemini_model": current})
        finally:
            globals()["_get"] = saved

    pro = _cands("gemini-2.5-pro")
    ck("a failing PRO model is never healed down to flash (Buddy's 2026-09-01 call)",
       pro and not any("flash" in m for m in pro))
    ck("  ...and a pinned version is preferred over a rolling alias (T55)",
       pro and not pro[0].endswith("latest"))
    ck("  ...and a stable config is not promoted onto a preview",
       not any("preview" in m for m in pro))

    fl = _cands("gemini-2.5-flash")
    ck("a failing FLASH model still heals within flash", fl and all("flash" in m for m in fl))
    ck("  ...pinned first there too", fl and not fl[0].endswith("latest"))
    ck("  ...but the alias is still available as a last resort",
       any(m.endswith("latest") for m in fl))

    prev = _cands("gemini-3.1-pro-preview")
    ck("a preview config MAY heal onto another preview (it is already there)",
       all("flash" not in m for m in prev))
    ck("image/embedding/robotics models are never candidates",
       not any(("image" in m or "embedding" in m) for m in _cands("gemini-2.5-pro") + fl))

    # ── S94: model-release drift ─────────────────────────────────────────────
    import tempfile as _tf2
    global MODEL_DRIFT_STATE
    _sv = (MODEL_DRIFT_STATE, globals()["_registry_digest"], globals()["urllib"])

    class _FakeResp:
        def __init__(self, payload): self._p = json.dumps(payload).encode()
        def read(self): return self._p
        def __enter__(self): return self
        def __exit__(self, *a): return False

    with _tf2.TemporaryDirectory() as td:
        MODEL_DRIFT_STATE = Path(td) / "model-drift.json"
        _tags = {"models": [{"name": "a:1", "digest": "sha256:aaaa"},
                            {"name": "b:1", "digest": "sha256:bbbb"}]}
        globals()["urllib"] = type("U", (), {"request": type("R", (), {
            "urlopen": staticmethod(lambda *a, **k: _FakeResp(_tags)),
            "Request": staticmethod(lambda *a, **k: None)})})
        try:
            globals()["_registry_digest"] = lambda n: {"a:1": "aaaa", "b:1": "bbbb"}[n]
            line, notify = check_model_drift()
            ck("all tags matching the registry reports current, notifies nothing",
               "2 current" in line and not notify)

            globals()["_registry_digest"] = lambda n: {"a:1": "aaaa", "b:1": "zzzz"}[n]
            line, notify = check_model_drift()
            ck("a rebuilt upstream tag is reported STALE and notified once",
               "STALE" in line and "b:1" in line and notify)
            line, notify = check_model_drift()
            ck("  ...and NOT notified again for the same upstream build",
               "STALE" in line and not notify)

            globals()["_registry_digest"] = lambda n: {"a:1": "aaaa", "b:1": "yyyy"}[n]
            line, notify = check_model_drift()
            ck("  ...but IS notified again when upstream moves AGAIN", notify)

            globals()["_registry_digest"] = lambda n: ""
            line, notify = check_model_drift()
            ck("an unreachable registry reports UNCHECKED, never 'current'",
               "unchecked" in line and "0 current" in line and not notify)
        finally:
            MODEL_DRIFT_STATE, globals()["_registry_digest"], globals()["urllib"] = _sv

    # ── S95: cloud model releases ────────────────────────────────────────────
    import tempfile as _tf3
    global CLOUD_MODELS_STATE
    _sv3 = (CLOUD_MODELS_STATE, globals()["_list_cloud_models"])
    _CREDS = {"anthropic_api_key": "x", "claude_model": "claude-haiku-4-5-20251001",
              "openai_api_key": "x", "openai_model": "gpt-4.1"}
    with _tf3.TemporaryDirectory() as td:
        CLOUD_MODELS_STATE = Path(td) / "cloud-models.json"
        catalog = {"anthropic": {"claude-haiku-4-5-20251001", "claude-opus-5"},
                   "openai": {"gpt-4.1", "babbage-002", "chatgpt-image-latest"}}
        globals()["_list_cloud_models"] = lambda p, c: catalog.get(p)
        try:
            line, notify = check_cloud_model_releases(_CREDS)
            ck("first run SEEDS the baseline and never alerts (else ~200 'new')",
               "baseline seeded" in line and not notify)
            line, notify = check_cloud_model_releases(_CREDS)
            ck("second run with no change says nothing new",
               "nothing new" in line and not notify)

            catalog["anthropic"] = catalog["anthropic"] | {"claude-fable-5-1"}
            line, notify = check_cloud_model_releases(_CREDS)
            ck("a genuinely new model in OUR family is reported and notified",
               notify and "claude-fable-5-1" in line)
            line, notify = check_cloud_model_releases(_CREDS)
            ck("  ...and not reported again on the next run", not notify)

            catalog["openai"] = catalog["openai"] | {"gpt-image-2", "davinci-003"}
            line, notify = check_cloud_model_releases(_CREDS)
            ck("an out-of-family model (davinci) is ignored", "davinci" not in line)
            ck("  ...and an in-family IMAGE model is ignored too",
               "gpt-image-2" not in line and not notify)

            globals()["_list_cloud_models"] = lambda p, c: None
            line, notify = check_cloud_model_releases(_CREDS)
            ck("an unreachable provider reports UNCHECKED, never 'nothing new'",
               "unchecked" in line and "nothing new" not in line and not notify)
        finally:
            CLOUD_MODELS_STATE, globals()["_list_cloud_models"] = _sv3

    # S146: chained in so `model_health.py --selftest` covers it too. A test
    # nothing invokes is not a test -- the dev-loop's gate 2 runs exactly this
    # entry point.
    fails += selftest_delist()
    fails += selftest_save_field()   # S300 (T95)
    fails += selftest_coverage()     # S301 (Kimi)

    # ── S173: the tailnet check. Driven with fixtures, because the live tailnet
    #    is not a test -- on the day this shipped it happened to have CIRRUS
    #    offline, and a green run against a healthy fleet proves nothing.
    _SELF_C1 = {"HostName": "cumulus1", "Online": True}
    _tn = [
        # (label, status, must_flag_substring_or_None)
        ("the real S173 failure: cirrus offline 21d, seen from cumulus1",
         {"BackendState": "Running", "Self": _SELF_C1,
          "Peer": {"a": {"HostName": "cirrus", "Online": False,
                         "LastSeen": "2026-08-22T17:47:42Z"},
                   "b": {"HostName": "cumulus2", "Online": True}}}, "cirrus is OFFLINE"),
        ("this node logged out -- the box reports its OWN blind spot",
         {"BackendState": "NeedsLogin", "Self": {"HostName": "cirrus", "Online": False},
          "Peer": {}}, "not on the tailnet"),
        ("a re-auth that came back as cirrus-1 is caught, not silently passed",
         {"BackendState": "Running", "Self": _SELF_C1,
          "Peer": {"a": {"HostName": "cirrus-1", "Online": True},
                   "b": {"HostName": "cumulus2", "Online": True}}}, "ABSENT"),
        ("Self Online=False flags even when the backend says Running",
         {"BackendState": "Running", "Self": {"HostName": "cumulus1", "Online": False},
          "Peer": {"a": {"HostName": "cirrus", "Online": True},
                   "b": {"HostName": "cumulus2", "Online": True}}}, "Online=False"),
        ("a missing LastSeen still reports OFFLINE -- no timestamp, no excuse",
         {"BackendState": "Running", "Self": _SELF_C1,
          "Peer": {"a": {"HostName": "cirrus", "Online": False},
                   "b": {"HostName": "cumulus2", "Online": True}}}, "cirrus is OFFLINE"),
        ("a HEALTHY fleet is silent -- the control, without which the rest is noise",
         {"BackendState": "Running", "Self": _SELF_C1,
          "Peer": {"a": {"HostName": "cirrus", "Online": True},
                   "b": {"HostName": "cumulus2", "Online": True}}}, None),
    ]
    for _label, _st, _want in _tn:
        _probs, _summary = tailnet_verdict(_st)
        _ok = (not _probs) if _want is None else any(_want in x for x in _probs)
        print(f"  [{'OK ' if _ok else 'FAIL'}] tailnet: {_label}")
        fails += 0 if _ok else 1
    # rule 3b scoping: a laptop is not a server. Flagging it daily is how this
    # check would get muted, so its absence from the alert is itself asserted.
    _probs, _ = tailnet_verdict(
        {"BackendState": "Running", "Self": _SELF_C1,
         "Peer": {"a": {"HostName": "cirrus", "Online": True},
                  "b": {"HostName": "cumulus2", "Online": True},
                  "c": {"HostName": "buddyss-macbook-pro", "Online": False}}})
    _ok = not any("macbook" in x for x in _probs)
    print(f"  [{'OK ' if _ok else 'FAIL'}] tailnet: an offline LAPTOP is not an alert (cry-wolf guard)")
    fails += 0 if _ok else 1
    # S173, found by running the check FOR REAL on CIRRUS: a logged-out node
    # sees no peers, so evaluating them named cumulus1 and cumulus2 ABSENT while
    # both were up. One fault must not produce three alarms, two of them against
    # healthy machines. Asserted in BOTH directions so the gate cannot be
    # loosened (peers ignored when local is broken) or tightened into silence
    # (peers still evaluated when local is fine) without a FAIL.
    _probs, _ = tailnet_verdict(
        {"BackendState": "NeedsLogin", "Self": {"HostName": "cirrus", "Online": False},
         "Peer": {}})
    _ok = len(_probs) == 1 and "not on the tailnet" in _probs[0]
    print(f"  [{'OK ' if _ok else 'FAIL'}] tailnet: a logged-out node blames ONLY itself, never its peers")
    fails += 0 if _ok else 1
    _probs, _ = tailnet_verdict(
        {"BackendState": "Running", "Self": {"HostName": "cumulus1", "Online": True},
         "Peer": {"a": {"HostName": "cirrus", "Online": False},
                  "b": {"HostName": "cumulus2", "Online": True}}})
    _ok = any("cirrus is OFFLINE" in x for x in _probs)
    print(f"  [{'OK ' if _ok else 'FAIL'}] tailnet: ...but a HEALTHY node still audits its peers")
    fails += 0 if _ok else 1
    # S576, measured on cumulus1 the day CIRRUS re-registered: the stale
    # record (same HostName, DNS name cirrus-1) shadowed the live one. Both
    # dict orders, because the bug depended on which record came last.
    _live = {"HostName": "cirrus", "Online": True}
    _dead = {"HostName": "cirrus", "Online": False, "LastSeen": "2026-10-01T12:15:21Z"}
    for _order in ((_dead, _live), (_live, _dead)):
        _probs, _ = tailnet_verdict(
            {"BackendState": "Running", "Self": _SELF_C1,
             "Peer": {"a": _order[0], "b": _order[1],
                      "c": {"HostName": "cumulus2", "Online": True}}})
        _ok = not _probs
        print(f"  [{'OK ' if _ok else 'FAIL'}] tailnet: a stale duplicate record does not hide the live one "
              f"({'dead first' if _order[0] is _dead else 'live first'})")
        fails += 0 if _ok else 1

    # S576: mail authentication for the sending domain.
    def _mk(label, cond):
        nonlocal fails
        print(f"  [{'OK ' if cond else 'FAIL'}] mail-auth: {label}")
        fails += 0 if cond else 1
    _dig = (";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n"
            "google._domainkey.example.org. 300 IN CNAME k.example.net.\n"
            'k.example.net. 300 IN TXT "v=DKIM1; k=rsa; p=MIIBAA" "QAB"\n')
    _mk("dig parser joins split TXT strings and skips CNAME lines",
        parse_dig_txt(_dig) == ("NOERROR", ["v=DKIM1; k=rsa; p=MIIBAAQAB"]))
    _mk("dig parser reports no reply as rcode None",
        parse_dig_txt(";; connection timed out; no servers could be reached\n")[0] is None)
    _good = {"spf": ("NOERROR", ["v=spf1 include:_spf.google.com ~all", "google-site-verification=x"]),
             "dkim": ("NOERROR", ["v=DKIM1; k=rsa; p=MIIBAAQAB"]),
             "dmarc": ("NOERROR", ["v=DMARC1; p=none;"])}
    _p, _r = mail_auth_verdict(_good)
    _mk("the live cumulustask.com shape passes (the control)", not _p and len(_r) == 3)
    for _label, _patch, _want in (
            ("NO DMARC record is the 2026-11-06 outage", {"dmarc": ("NXDOMAIN", [])}, "NO DMARC"),
            ("two SPF records are an error", {"spf": ("NOERROR", ["v=spf1 -all", "v=spf1 include:_spf.google.com ~all"])}, "2 SPF"),
            ("SPF without Google is caught", {"spf": ("NOERROR", ["v=spf1 include:spf.protection.outlook.com -all"])}, "authorize Google"),
            ("a revoked DKIM key is caught", {"dkim": ("NOERROR", ["v=DKIM1; k=rsa; p="])}, "REVOKED"),
            ("a DMARC record with no policy is caught", {"dmarc": ("NOERROR", ["v=DMARC1; rua=mailto:a@b.c"])}, "no valid policy"),
            ("a SERVFAIL is unmeasured, not missing", {"dkim": ("SERVFAIL", [])}, "not measured")):
        _p, _ = mail_auth_verdict({**_good, **_patch})
        _mk(_label, len(_p) == 1 and _want in _p[0])
    _p, _ = mail_auth_verdict({"spf": ("NXDOMAIN", []), "dkim": ("NXDOMAIN", []), "dmarc": (None, [])})
    _mk("problem text has no Markdown metacharacters (alert must survive Telegram)",
        len(_p) == 3 and not any(c in x for x in _p for c in "_*[`"))

    with tempfile.TemporaryDirectory() as _td:       # never the live state file (T32)
        _sp = Path(_td) / "mail-auth.json"
        _calls = []
        def _look(answers):
            def f(name):
                _calls.append(name)
                return answers["dmarc" if name.startswith("_dmarc.") else
                               "dkim" if "._domainkey." in name else "spf"]
            return f
        _line, _n = check_mail_auth({"outlook_email": "x@gmail.com"}, _look(_good), _sp)
        _mk("a provider-managed domain is skipped without a lookup", not _n and not _calls)
        _c = {"outlook_email": "cumulus@example.org"}
        _line, _n = check_mail_auth(_c, _look(_good), _sp)
        _mk("first healthy run is quiet and records a baseline", not _n and _sp.exists())
        _mk("it looks up the records receivers read",
            {"example.org", "google._domainkey.example.org", "_dmarc.example.org"} <= set(_calls))
        _line, _n = check_mail_auth(_c, _look(_good), _sp)
        _mk("an unchanged healthy run is quiet", not _n)
        _rot = {**_good, "dkim": ("NOERROR", ["v=DKIM1; k=rsa; p=NEWKEY"])}
        _line, _n = check_mail_auth(_c, _look(_rot), _sp)
        _mk("a changed record is told", _n and "DKIM record CHANGED" in _line)
        _line, _n = check_mail_auth(_c, _look(_rot), _sp)
        _mk("...once", not _n)
        _bad = {**_rot, "dmarc": ("NXDOMAIN", [])}
        _line, _n = check_mail_auth(_c, _look(_bad), _sp)
        _line2, _n2 = check_mail_auth(_c, _look(_bad), _sp)
        _mk("a missing record is told EVERY run (outage, not event)", _n and _n2 and "NO DMARC" in _line)
        _line, _n = check_mail_auth(_c, _look(_rot), _sp)
        _mk("a broken run does not overwrite the baseline", not _n)

    _sent = []
    def _fake_open(url, data=None, timeout=None):
        _sent.append(urllib.parse.parse_qs(data.decode()))
        if len(_sent) == 1:
            raise urllib.error.HTTPError(url, 400, "can't parse entities", {}, None)
    tg("bad _markdown", _creds={"telegram_bot_token": "t", "telegram_user_id": "1"}, _open=_fake_open)
    _mk("tg retries a Markdown 400 as plain text instead of losing the alert",
        len(_sent) == 2 and "parse_mode" in _sent[0] and "parse_mode" not in _sent[1])

    print("PASS" if not fails else f"{fails} FAILURE(S)")
    return 1 if fails else 0


if __name__ == "__main__":
    # S91: accepted only a bare `selftest`, while every other module in this
    # repo (dev_agent, dev_loop, supervisor/tools) uses `--selftest` — so the
    # obvious invocation ran MAIN against a live box instead of the tests.
    if "selftest" in sys.argv or "--selftest" in sys.argv:
        sys.exit(selftest())
    main()
