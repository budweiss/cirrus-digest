#!/usr/bin/env python3
"""
CIRRUS Telegram Bot
Listens for commands from Buddy's Telegram account only.
Allows remote control of CIRRUS digest system from iPhone.

Commands:
  /help       - show available commands
  /status     - show CIRRUS status and last digest times
  /disk       - show disk usage
  /daily      - run daily digest now
  /weekly     - run weekly digest now
  /sources    - list all monitored sources
  /latest     - show latest digest summary
  /actions    - show latest action items
  /approve    - review and approve pending recommendations
  /omit       - add a sender to the email omit list
  /omitlist   - show the current email omit list
"""
import knowledge_freshness

import warnings
warnings.filterwarnings("ignore", category=Warning, module="urllib3")

import json
import os
import re
import requests
import subprocess
import threading
import shutil
import sys
import time
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

# S84: the error path in api_call had no backoff, which is why ONE duplicate
# process became ~268,000 log lines. The policy lives in its own module so it
# can be selftested -- this file deliberately has none (see __main__).
from api_backoff import Backoff, retry_after_from
from macbook_availability import status as macbook_availability, overdue as macbook_overdue, clear_returned_window

try:
    import llm_budget as _B      # S135: ledger every cloud call (LOCAL-MODEL-PLAN.md step 6b)
except Exception:                # optional -- the bot must run without it
    _B = None

# ── Config ──────────────────────────────────────────────────────────────────

CONFIG_PATH = Path.home() / "projects/cirrus-digest/config/sources.json"
CREDS_PATH  = Path.home() / "projects/cirrus-digest/config/credentials.json"

from runtime_config import load_sources
# S523: only the explicit test entry point uses synthetic configuration.
# Imports and normal service startup retain the real, fail-closed loader.
if __name__ == "__main__" and sys.argv[1:] == ["--selftest"]:
    import tempfile
    import atexit
    _test_home = tempfile.TemporaryDirectory(prefix="cirrus-bot-config-test-")
    atexit.register(_test_home.cleanup)
    CONFIG = {"digest": {"output_dir": _test_home.name,
                         "log_dir": _test_home.name,
                         "ollama_host": "http://127.0.0.1:1",
                         "ollama_model": "test-only"}}
    CREDS = {"telegram_user_id": "0"}
    CREDS["telegram_bot_" + "token"] = "test-only"
else:
    CONFIG = load_sources(CONFIG_PATH)
    with open(CREDS_PATH) as f:
        CREDS = json.load(f)

DIGEST_CFG    = CONFIG["digest"]
OUTPUT_DIR    = Path(DIGEST_CFG["output_dir"])
LOG_DIR       = Path(DIGEST_CFG["log_dir"])
ACTIONS_DIR   = OUTPUT_DIR / "actions"
PROPOSALS_DIR = OUTPUT_DIR / "proposals"
WHISPER_CACHE = Path.home() / ".cache" / "whisper"
PROJECT_DIR   = Path.home() / "projects/cirrus-digest"
EMAIL_OMIT_PATH = PROJECT_DIR / "config/email_omit.txt"

BOT_TOKEN     = CREDS["telegram_bot_token"]
ALLOWED_ID    = int(CREDS["telegram_user_id"])
API_URL       = f"https://api.telegram.org/bot{BOT_TOKEN}"
OLLAMA_HOST   = DIGEST_CFG["ollama_host"]
# Per-node display name so beta (CUMULUS) messages are distinct from prod (CIRRUS).
# Defaults to CIRRUS for backward-compat; overridable via NODE_NAME env or mail_from_name.
NODE_NAME     = os.environ.get("NODE_NAME") or CREDS.get("mail_from_name") or "CIRRUS"
MODEL         = DIGEST_CFG["ollama_model"]

# ── External LLM fallback (added 2026-06-14) ────────────────────────────────
# When the local qwen2.5:72b model is uncertain or unavailable for /ask, fall
# back to a hosted API in this order: Gemini -> Grok -> Claude. Any key left
# blank/missing in credentials.json simply disables that tier (no error).
# Model names are overridable via credentials.json since provider model
# names/availability change over time - verify these are still current.
GEMINI_API_KEY    = CREDS.get("gemini_api_key", "")
GROK_API_KEY      = CREDS.get("grok_api_key", "")
ANTHROPIC_API_KEY = CREDS.get("anthropic_api_key", "")

GEMINI_MODEL = CREDS.get("gemini_model", "gemini-2.0-flash")
GROK_MODEL   = CREDS.get("grok_model", "grok-3-mini")
CLAUDE_MODEL = CREDS.get("claude_model", "claude-haiku-4-5-20251001")

# ── Helpers ──────────────────────────────────────────────────────────────────

def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    log_file = LOG_DIR / "bot.log"
    with open(log_file, "a") as f:
        f.write(line + "\n")

# S84: one shared streak for the whole process. It is deliberately module-level
# and not per-call — the thing being backed off is "this bot talking to this
# API", and a per-call object would reset on every iteration, i.e. no backoff.
_BACKOFF = Backoff()


def _back_off(method, payload):
    """Sleep for the current backoff, and SAY so. Returns nothing.

    The log line matters as much as the sleep. Without it a 60s wait is
    indistinguishable from a hang, and "the bot went quiet" is exactly the
    symptom nobody could explain during the S83 incident.
    """
    delay = _BACKOFF.failure(retry_after_from(payload))
    if delay > 0:
        log(f"backing off {delay:.0f}s after {_BACKOFF.failures} "
            f"consecutive API error(s) ({method})")
        time.sleep(delay)


def _api_error_line(method, e, body):
    """The one-line API error log, with Telegram's own reason when it gave
    one (S168). The bare HTTP status ("400: Bad Request") never says WHICH
    rejection it was — can't parse entities, message empty, chat not found —
    and those demand different fixes; on 2026-09-12 the /builds and /approve
    400s were provable only by reconstructing the queue after the fact."""
    desc = body.get("description", "") if isinstance(body, dict) else ""
    return f"API error ({method}): {e}" + (f" — {desc[:140]}" if desc else "")


def tg_parts(text, limit=3900):
    """S382: split a workflow answer into sequential message-sized parts.

    Telegram rejects any sendMessage above its 4096-char hard cap; the old
    call site sliced text[:3900] SILENTLY, so the tail of a long /work answer
    was lost with no marker. Returns [] only for empty input."""
    parts = []
    while text:
        parts.append(text[:limit])
        text = text[limit:]
    return parts


def api_call(method, params=None):
    url = f"{API_URL}/{method}"
    if params:
        data = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(url, data=data)
    else:
        req = urllib.request.Request(url)
    # Socket timeout must EXCEED any Telegram long-poll timeout param,
    # otherwise every quiet getUpdates poll (timeout=30) hits the 30s socket
    # limit and logs "read operation timed out" — the cause of the constant
    # timeout spam in bot.log.
    poll_timeout = int(params.get("timeout", 0)) if params else 0
    try:
        with urllib.request.urlopen(req, timeout=max(30, poll_timeout + 15)) as resp:
            result = json.loads(resp.read())
        # S84: reset the streak HERE, on a real answer from Telegram. Every
        # path below is an error and must cost time before the caller can loop.
        _BACKOFF.success()
        return result
    except urllib.error.HTTPError as e:
        # Return the error body so callers can inspect ok/error_code
        try:
            body = json.loads(e.read())
        except Exception:
            body = {"ok": False, "error_code": e.code}
        log(_api_error_line(method, e, body))
        # 409 (a second bot on the same token) and 429 (flood control) both
        # arrive here INSTANTLY, so the poll loop used to spin as fast as the
        # network allowed: 12,400 lines in one minute, measured 2026-07-21.
        # The outer `except Exception: time.sleep(5)` in run_bot never fired,
        # because this function swallows the exception and returns a value.
        # A 429 carries its own retry_after; honour it rather than guess.
        _back_off(method, body)
        return body
    except Exception as e:
        log(f"API error ({method}): {e}")
        _back_off(method, None)
        return {}

TELEGRAM_MAX_LEN = 4000  # Telegram hard limit is 4096 chars; keep a margin

def split_for_telegram(text, max_len=TELEGRAM_MAX_LEN):
    """Split text into <= max_len chunks for sequential sendMessage calls.

    The old fixed-slice chunking (text[i:i+4000]) cut mid-line and
    mid-Markdown-entity, which caused HTTP 400s on long /research replies
    (unbalanced */`_ in a chunk) and made /approve items look truncated.
    Prefer breaking at the last newline in the window, then the last space;
    hard-cut only if a single unbroken line exceeds max_len.
    """
    chunks = []
    remaining = text
    while len(remaining) > max_len:
        window = remaining[:max_len]
        cut = window.rfind("\n")
        if cut < max_len // 2:
            cut = window.rfind(" ")
        if cut < max_len // 2:
            cut = max_len  # pathological: one giant unbroken line
        chunk = remaining[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].lstrip("\n ")
    if remaining.strip():
        chunks.append(remaining)
    return chunks or [text]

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


def send_message(chat_id, text):
    # Split long messages into multiple sequential messages BEFORE calling
    # sendMessage — Telegram rejects >4096-char messages with HTTP 400.
    chunks = split_for_telegram(text)
    total = len(chunks)
    if total > 1:
        log(f"send_message: splitting {len(text)}-char message into {total} chunks")
    delivered = True
    for n, chunk in enumerate(chunks, 1):
        result = api_call("sendMessage", {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "Markdown"
        })
        # Telegram rejects messages with unmatched/invalid markdown (400 error).
        # Retry as plain text so tool output with tabs, dashes, etc. always sends.
        if not result.get("ok"):
            retry = api_call("sendMessage", {
                "chat_id": chat_id,
                "text": chunk,
            })
            # S168: say the recovery out loud. Until now a markdown 400 plus
            # a successful plain-text retry left ONLY the error line in
            # bot.log, so the morning brief counted a delivered message as a
            # failure ("2 error line(s)", 2026-09-12).
            delivered = delivered and bool(retry.get("ok"))
            if retry.get("ok"):
                log("sendMessage: markdown rejected — delivered as plain text")
        if n < total:
            time.sleep(0.5)
    if hasattr(text, '_request_measurement'):
        request_telemetry.delivery(text, delivered)
    return delivered


def send_alert(chat_id, text):
    """A message the bot starts on its own (not a reply to Buddy): also kept
    in the Telegram outbox for Telewarden (S592)."""
    _outbox(text, send_message(chat_id, text), BOT_TOKEN)

def folder_size_gb(path: Path) -> float:
    if not path.exists():
        return 0.0
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return total / (1024 ** 3)

def free_disk_gb() -> float:
    usage = shutil.disk_usage(Path.home())
    return usage.free / (1024 ** 3)

def find_latest(pattern):
    files = sorted(OUTPUT_DIR.glob(pattern), reverse=True)
    return files[0] if files else None

def find_latest_action(prefix):
    if not ACTIONS_DIR.exists():
        return None
    files = sorted(ACTIONS_DIR.glob(f"{prefix}-*.md"), reverse=True)
    return files[0] if files else None

# ── External LLM fallback helpers ───────────────────────────────────────────

UNCERTAIN_PATTERNS = [
    r"\bdon'?t know\b",
    r"\bdo not know\b",
    r"\bnot sure\b",
    r"\bcannot determine\b",
    r"\bunable to determine\b",
    r"\bdon'?t have (?:access|enough)\b",
    r"\bdo not have (?:access|enough)\b",
    # Catches "does/doesn't/don't ... contain/have ... information/knowledge",
    # regardless of what comes between (e.g. "contain information about X",
    # "contain enough information", "have any information").
    r"\b(?:does not|doesn'?t|do not|don'?t)\b[^.\n]{0,40}\b(?:contain|have)\b[^.\n]{0,40}\b(?:information|knowledge|data|details)\b",
    r"\bno (?:relevant )?(?:past )?(?:information|knowledge|data)\b",
    r"\bnot enough context\b",
]

UNCERTAIN_RE = re.compile("|".join(UNCERTAIN_PATTERNS), re.IGNORECASE)

# Matches a leading sentence where the model comments on the provided context
# rather than answering — e.g. "The provided context does not contain
# information about X." followed by the real answer. Stripped before
# is_uncertain() so a correct answer isn't rejected due to the preamble.
CONTEXT_DISCLAIMER_RE = re.compile(
    r'^[^.!?]*\b(?:provided context|background context|context (?:provided|given|above))\b'
    r'[^.!?]*[.!?]\s*',
    re.IGNORECASE
)

def is_uncertain(answer: str) -> bool:
    """True if `answer` is empty/too short or hedges in a way that suggests
    the local model couldn't really answer the question."""
    if not answer or len(answer.strip()) < 10:
        return True
    return bool(UNCERTAIN_RE.search(answer.replace("’", "'")))


# S654: "I don't have a tool to look up sunrise times... check timeanddate.com"
# passed is_uncertain, so /ask sent Buddy to websites and the search-grounded
# Gemini fallback never ran. Applied ONLY to the tool-loop and local answers;
# a fallback answer that cites a website is still accepted.
DEFLECTION_RE = re.compile("|".join([
    r"\b(?:don'?t|do not) have (?:a |any |the )?(?:tools?|ability|way|real-time|live)\b",
    r"\b(?:can'?t|cannot|unable to|not able to)\b[^.\n]{0,30}\b(?:access|look (?:it )?up|browse|search\w*|retrieve)\b",
    r"\bmy (?:available )?tools are limited\b",
    r"\b(?:check|visit|use) (?:a |the )?(?:weather |search )?(?:website|site|search engine)\b",
]), re.IGNORECASE)


def is_deflection(answer: str) -> bool:
    """True for an uncertain answer, or one that points elsewhere instead of answering."""
    return is_uncertain(answer) or bool(DEFLECTION_RE.search(answer.replace("’", "'")))

def _ledger(provider, model, data, task, prompt="", reply="", creds=None, wall_seconds=None):
    """S135 (LOCAL-MODEL-PLAN.md step 6b): one spend-ledger row for a cloud call
    this file makes with its own requests.post, from the provider's REAL usage
    fields -- Anthropic `usage.input_tokens`, xAI `usage.prompt_tokens`, Gemini
    `usageMetadata.promptTokenCount` -- falling back to the prompt/reply lengths
    only if a field is missing. Best-effort: never raises, never blocks a reply.
    These three helpers were two of the seven callers llm-spend-report could not
    see; llm_providers.call() covers the rest."""
    if _B is None:
        return None
    try:
        d = data or {}
        if provider == "anthropic":
            u = d.get("usage") or {}
            i, o = u.get("input_tokens"), u.get("output_tokens")
        elif provider == "gemini":
            u = d.get("usageMetadata") or {}
            i, o = u.get("promptTokenCount"), u.get("candidatesTokenCount")
        else:                                   # OpenAI-compatible (xAI)
            u = d.get("usage") or {}
            i, o = u.get("prompt_tokens"), u.get("completion_tokens")
        return _B.record_call(CREDS if creds is None else creds, provider, model,
                              len(prompt or ""), len(reply or ""),
                              in_tok=i, out_tok=o, task=task,
                              **_B.response_metrics(d, wall_seconds))
    except Exception:
        return None


def call_gemini(prompt: str, timeout: int = 60):
    if not GEMINI_API_KEY:
        return None
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}")
    # google_search grounding gives Gemini live web access (same as the
    # iPhone Gemini app) — required for real-time questions like sports
    # scores, current news, etc. Works with gemini-2.x models.
    request_telemetry.mark('cloud_attempt')
    started = time.monotonic()
    resp = requests.post(url, json={
        "system_instruction": {"parts": [{"text": knowledge_freshness.instruction(GEMINI_MODEL)}]},
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
    }, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    elapsed = time.monotonic() - started
    # Gemini splits responses containing code blocks into MULTIPLE parts.
    # Taking only parts[0] silently truncated every proposal at its first
    # code fence (the cause of proposals missing their sketch + Risks
    # sections). Join ALL text parts.
    #
    # S96: this was `data["candidates"][0]["content"]["parts"]`, unguarded —
    # the SAME line S91 fixed in llm_providers.py, still live here. Found by
    # asking why Skywarden kept repairing cirrus-modelhealth (4 days in 14):
    # the root cause there was this exact KeyError, surfacing as the bare
    # string 'parts' — an error naming neither provider, cause, nor fix.
    #
    # A candidate that finishes on MAX_TOKENS or a safety block carries a
    # `content` with NO `parts`, and a fully-blocked prompt returns no
    # `candidates` at all. This call is MORE exposed than the one S91 fixed,
    # not less: it requests google_search grounding, and grounded answers run
    # longer and trip safety filters more often than a bare completion.
    #
    # Raising (rather than returning "") is deliberate: ask_with_fallback
    # catches per-provider exceptions and moves to Grok, so a diagnostic error
    # degrades exactly like any other provider failure while leaving a message
    # someone can act on.
    cand = (data.get("candidates") or [{}])[0]
    parts = ((cand.get("content") or {}).get("parts")) or []
    if not parts:
        _ledger("gemini", GEMINI_MODEL, data, "cirrus_bot:gemini", prompt, "", wall_seconds=elapsed)
        usage = data.get("usageMetadata") or {}
        raise RuntimeError(
            f"gemini returned no content: finishReason="
            f"{cand.get('finishReason')!r}, "
            f"{usage.get('thoughtsTokenCount', 0)} thinking token(s). "
            f"A thinking model spends maxOutputTokens before emitting text; a "
            f"MAX_TOKENS finish here means the budget is below its preamble. "
            f"SAFETY means the grounded answer was filtered.")
    _txt = "".join(p.get("text", "") for p in parts).strip()
    _ledger("gemini", GEMINI_MODEL, data, "cirrus_bot:gemini", prompt, _txt, wall_seconds=elapsed)
    return _txt

def call_grok(prompt: str, timeout: int = 60):
    if not GROK_API_KEY:
        return None
    request_telemetry.mark('cloud_attempt')
    started = time.monotonic()
    resp = requests.post(
        "https://api.x.ai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROK_API_KEY}"},
        json={"model": GROK_MODEL, "messages": knowledge_freshness.messages([{"role": "user", "content": prompt}], GROK_MODEL)},
        timeout=timeout
    )
    resp.raise_for_status()
    data = resp.json()
    elapsed = time.monotonic() - started
    _txt = data["choices"][0]["message"]["content"].strip()
    _ledger("grok", GROK_MODEL, data, "cirrus_bot:grok", prompt, _txt, wall_seconds=elapsed)
    return _txt

def call_claude(prompt: str, timeout: int = 60):
    if not ANTHROPIC_API_KEY:
        return None
    request_telemetry.mark('cloud_attempt')
    started = time.monotonic()
    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={"model": CLAUDE_MODEL, "system": knowledge_freshness.instruction(CLAUDE_MODEL), "max_tokens": 1024,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=timeout
    )
    resp.raise_for_status()
    data = resp.json()
    elapsed = time.monotonic() - started
    _txt = data["content"][0]["text"].strip()
    _ledger("anthropic", CLAUDE_MODEL, data, "cirrus_bot:claude", prompt, _txt, wall_seconds=elapsed)
    return _txt

FALLBACK_CHAIN = [
    ("Gemini", call_gemini),
    ("Grok", call_grok),
    ("Claude", call_claude),
]

def ask_with_fallback(prompt: str):
    """Try each configured external LLM in order. Returns (answer, name) for
    the first one that responds with a non-empty, non-hedging answer, or
    (None, None) if none are configured or all fail."""
    for name, fn in FALLBACK_CHAIN:
        try:
            answer = fn(prompt)
        except Exception as e:
            log(f"Fallback {name} error: {e}")
            continue
        if answer:
            # Strip any leading context-disclaimer sentence before checking
            # uncertainty — Gemini sometimes prefixes a correct answer with
            # "The provided context does not contain information about X."
            # which would otherwise trip is_uncertain() and discard the answer.
            cleaned = CONTEXT_DISCLAIMER_RE.sub("", answer).strip()
            if cleaned and not is_uncertain(cleaned):
                return cleaned, name
        log(f"Fallback {name} answer rejected (empty or uncertain): {answer!r}")
    return None, None

# ── Commands ──────────────────────────────────────────────────────────────────

def cmd_help():
    return """🤖 *CIRRUS Bot — Available Commands*

/status — CIRRUS status and last digest times
/netstatus — blocking, evidence collection and incident-control health
/incidents — identified Python incidents (sanitized IDs only)
/block <incident ID> — block that incident destination on its server
/pause <incident ID> — pause an exactly matched managed job
/controls — list manual blocks and pauses
/resume <action ID> — preview restoration; repeat with confirm to apply
/disk — disk usage and file counts
/daily — run daily digest now
/weekly — run weekly digest now
/sources — list all monitored sources
/latest — show latest daily digest summary
/actions — show latest action items
/approve — review and approve pending recommendations
/deferred — parked items (blocked on CUMULUS/hardware or missing info)
/revive <N|cumulus> — un-park a deferred item (or all hardware items)
/builds — Dev-Loop builds awaiting your ship/discard confirm
/proposals — list generated implementation proposals (numbered)
/accept <N|name> — approve an open proposal (from /proposals)
/knowledge — show RAG knowledge base stats
/work <question> — tracked answer with local memory and verification
/workpublic <question> — public information; allow qualified cloud backup
/reply <request ID> <correction> — continue a tracked conversation
/workstatus [request ID] — view saved results and progress
/ask <question> — ask CIRRUS a question using past digest memory (falls back to Gemini/Grok/Claude if the local model is unsure)
🎙️ voice message — transcribed on this server, then answered like /ask, with a spoken reply
/research <topic> — search the web, fetch ~5 sources, and reply with a research brief (runs in background)
/todo <text> — add a new item to the work queue (shows up in /approve)
/detail <keyword> :: <context> — add more detail to an existing pending item
/pullmodel <name> — pull an Ollama model on CIRRUS (runs in background, notifies when done)
/omit <sender> — skip future emails from this sender/address
/omitlist — show the current email omit list
/help — show this message

*Approval replies:*
`approve 1` — approve item 1
`reject 2` — reject item 2
`approve all` — approve everything
`reject all` — reject everything

*Dev-Loop replies:*
`ship 1` — deploy tested build 1 (snapshot → push → verify → auto-rollback)
`discard 1` — drop tested build 1"""

STALE_PROPOSAL_DAYS = 7

def stale_proposal_count(days=STALE_PROPOSAL_DAYS) -> int:
    """Count proposal-*.md files older than `days` whose checklist still
    has 'Reviewed by Buddy' unchecked."""
    if not PROPOSALS_DIR.exists():
        return 0
    cutoff = datetime.now() - timedelta(days=days)
    count = 0
    for f in PROPOSALS_DIR.glob("proposal-*.md"):
        try:
            date_str = "-".join(f.stem.split("-")[1:4])  # YYYY-MM-DD
            file_date = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            continue
        if file_date < cutoff:
            text = f.read_text()
            if "- [ ] Reviewed by Buddy" in text:
                count += 1
    return count

def cmd_status():
    # Last digest files
    last_daily  = find_latest("daily-*.md")
    last_weekly = find_latest("digest-*.md")

    daily_time  = datetime.fromtimestamp(last_daily.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if last_daily else "Never"
    weekly_time = datetime.fromtimestamp(last_weekly.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if last_weekly else "Never"

    daily_count  = len(list(OUTPUT_DIR.glob("daily-*.md")))
    weekly_count = len(list(OUTPUT_DIR.glob("digest-*.md")))
    free_gb      = free_disk_gb()
    stale        = stale_proposal_count()

    status_text = f"""🖥 *{NODE_NAME} Status*

*Last daily digest:* {daily_time}
*Last weekly digest:* {weekly_time}

*Files stored:* {weekly_count} weekly, {daily_count} daily
*Free disk:* {free_gb:.1f} GB
*Time on {NODE_NAME}:* {datetime.now().strftime("%Y-%m-%d %H:%M")}

✅ {NODE_NAME} is running"""

    if stale:
        status_text += f"\n\n📋 {stale} proposal(s) pending review for " \
                        f"{STALE_PROPOSAL_DAYS}+ days — check /proposals"

    # MacBook watchdog heartbeat (Session 35; sleep-notice Session 39)
    hb = _load_heartbeat("macbook")
    availability = macbook_availability()
    if availability["mode"] == "offline":
        until = datetime.fromtimestamp(availability["until"]).strftime("%Y-%m-%d %H:%M")
        status_text += f"\n\n💤 MacBook: planned offline until {until} (server time)"
    elif availability["mode"] == "expired" and (not hb or hb.get("status") == "sleeping" or
            datetime.fromisoformat(hb["ts"]).timestamp() < availability["until"]):
        status_text += "\n\n⚠️ MacBook: planned offline window expired; return not confirmed"
    elif hb:
        age = int((datetime.now() - datetime.fromisoformat(hb["ts"])).total_seconds() // 60)
        if hb.get("status") == "sleeping":
            # Deliberate sleep (sleepwatcher notice) — expected quiet, not a fault.
            slept_at = hb.get("ts", "")[11:16]
            status_text += f"\n\n💤 MacBook: sleeping since {slept_at} ({age} min)"
        else:
            icon = "🫀" if hb.get("status") == "ok" and age <= HB_STALE_MIN else "⚠️"
            status_text += (f"\n\n{icon} MacBook runner heartbeat: {age} min ago "
                            f"({hb.get('status','?')})")
            if hb.get("status") != "ok":
                status_text += f"\n_{hb.get('note','')[:150]}_"
    else:
        status_text += "\n\n🫀 MacBook runner heartbeat: none recorded yet"

    return status_text

# ── MacBook heartbeat watchdog (Session 35) ──────────────────────────────────
# The MacBook's com.cowork.heartbeat agent pings /admin/heartbeat every 30 min
# (with self-heal reports). We alert Buddy when it goes stale (the runner /
# cookie-sync are probably dead too — exactly the 2026-07-14 outage class) or
# when it reports a repair/degradation. In-memory episode flags avoid spam.

HB_FILE      = PROJECT_DIR / "logs/heartbeats.json"
HB_STALE_MIN = 90            # alert when no ping for this many minutes
HB_QUIET_START = 22          # no stale alerts from 22:00...
HB_QUIET_END   = 8           # ...until 08:00 (MacBook sleep window)
HB_CHECK_SEC = 900           # how often the bot loop checks
_hb_watch = {"last_check": 0.0, "stale_alerted": False, "last_reported_ts": "",
             "last_reported_key": None}


def _hb_key(hb):
    """What a self-heal report says, without the parts that change each ping.
    S685: the same 'com.cowork.callbacks ... NOT REPAIRED' went out 11 times on
    11-25, once per 30-minute heartbeat, because only the timestamp was compared."""
    note = str(hb.get("note", "")).split("; routes:")[0]
    return hb.get("status"), re.sub(r"\d+", "#", note)

def _load_heartbeat(src="macbook"):
    try:
        return json.loads(HB_FILE.read_text()).get(src)
    except Exception:
        return None

def check_heartbeats():
    """Called from the bot loop every ~15 min; Telegrams on stale / non-ok."""
    now = time.time()
    if now - _hb_watch["last_check"] < HB_CHECK_SEC:
        return
    _hb_watch["last_check"] = now
    hb = _load_heartbeat("macbook")
    availability = macbook_availability()
    hb_time = 0.0
    try:
        hb_time = datetime.fromisoformat(hb["ts"]).timestamp() if hb and hb.get("status") != "sleeping" else 0.0
    except (ValueError, KeyError, TypeError):
        pass
    missed_return = macbook_overdue(availability, hb_time, now)
    if missed_return:
        if not _hb_watch["stale_alerted"]:
            _hb_watch["stale_alerted"] = True
            send_alert(ALLOWED_ID, "⚠️ MacBook planned offline window expired; no heartbeat since the expected return. Check the MacBook or extend its offline window.")
        return
    if availability["mode"] == "expired" and hb_time >= availability["until"]:
        clear_returned_window(availability)
    if not hb:
        return   # never seen — don't alarm on a not-yet-installed watchdog
    try:
        age_min = (datetime.now() - datetime.fromisoformat(hb["ts"])).total_seconds() / 60
    except Exception:
        return

    if age_min > HB_STALE_MIN:
        if availability["mode"] == "offline":
            _hb_watch["stale_alerted"] = False
            return
        # Deliberate sleep (Session 39): the MacBook's sleepwatcher pings
        # status=sleeping on its way down. A stale-but-sleeping heartbeat is
        # expected quiet — never alert. Wake resumes normal ok heartbeats.
        if hb.get("status") == "sleeping" and availability["mode"] != "invalid":
            _hb_watch["stale_alerted"] = False
            return
        # Quiet hours (22:00–08:00): the MacBook is usually just asleep —
        # the runner being unavailable then is expected, not an incident.
        # If it's still stale after 08:00, the next check alerts normally.
        # (Standing-autonomy fix, Session 35 — Buddy OK'd unprompted minor fixes.)
        hour = datetime.now().hour
        if hour >= HB_QUIET_START or hour < HB_QUIET_END:
            return
        if not _hb_watch["stale_alerted"]:
            _hb_watch["stale_alerted"] = True
            send_alert(ALLOWED_ID,
                f"⚠️ *MacBook watchdog is silent* — last heartbeat "
                f"{int(age_min)} min ago (status: {hb.get('status','?')}).\n"
                f"The Cowork runner + cookie-sync are likely down too.\n"
                f"Check: `launchctl list | grep cowork` (78 = TCC/FDA issue; "
                f"see COWORK-CONVENTIONS.md).")
        return

    if _hb_watch["stale_alerted"]:
        _hb_watch["stale_alerted"] = False
        send_alert(ALLOWED_ID, "✅ MacBook watchdog heartbeat is back.")

    # Fresh heartbeat with a self-heal / degradation report → surface it once.
    # ("sleeping" is a deliberate state, not a fault — never report it here.)
    if hb.get("status") == "ok":
        _hb_watch["last_reported_key"] = None      # a later recurrence is news again
    if hb.get("status") not in ("ok", "sleeping") and hb.get("ts") != _hb_watch["last_reported_ts"]:
        _hb_watch["last_reported_ts"] = hb.get("ts", "")
        if _hb_key(hb) == _hb_watch.get("last_reported_key"):
            return                                  # same report as last time (S685)
        _hb_watch["last_reported_key"] = _hb_key(hb)
        icon = "🔧" if hb.get("status") == "repaired" else "⚠️"
        text = (f"{icon} *MacBook self-heal report* ({hb.get('status')}):\n"
                f"{hb.get('note','')[:350]}")
        if not _hold(text, BOT_TOKEN, job="macbook_selfheal"):   # S685: Telewarden first
            send_alert(ALLOWED_ID, text)

def cmd_disk():
    digest_gb  = folder_size_gb(OUTPUT_DIR)
    whisper_gb = folder_size_gb(WHISPER_CACHE)
    free_gb    = free_disk_gb()

    daily_count  = len(list(OUTPUT_DIR.glob("daily-*.md"))) if OUTPUT_DIR.exists() else 0
    weekly_count = len(list(OUTPUT_DIR.glob("digest-*.md"))) if OUTPUT_DIR.exists() else 0
    action_count = len(list(ACTIONS_DIR.glob("*.md"))) if ACTIONS_DIR.exists() else 0

    warnings = []
    if digest_gb > 1.0:
        warnings.append("⚠️ Digest folder exceeds 1GB")
    if whisper_gb > 5.0:
        warnings.append("⚠️ Whisper cache exceeds 5GB")
    if free_gb < 50.0:
        warnings.append("⚠️ Free disk below 50GB")

    status = f"""💾 *CIRRUS Disk Usage*

*Digest folder:* {digest_gb:.2f} GB
*Whisper cache:* {whisper_gb:.2f} GB
*Free disk:* {free_gb:.1f} GB

*Files:* {weekly_count} weekly, {daily_count} daily, {action_count} action files
"""
    if warnings:
        status += "\n" + "\n".join(warnings)
    else:
        status += "\n✅ All within normal limits"

    return status

def cmd_sources():
    web_sources = CONFIG.get("web_sources", [])
    podcasts    = CONFIG.get("podcasts", [])
    email_cfg   = CONFIG.get("email", {})

    medium_sources   = [s["name"] for s in web_sources if s["type"] == "medium"]
    substack_sources = [s["name"] for s in web_sources if s["type"] == "substack"]
    podcast_names    = [p["name"] for p in podcasts]
    email_senders    = email_cfg.get("senders", [])

    result = "📡 *CIRRUS Monitored Sources*\n\n"
    result += "*📰 Medium:*\n" + "\n".join(f"• {s}" for s in medium_sources) + "\n\n"
    result += "*📬 Substack:*\n" + "\n".join(f"• {s}" for s in substack_sources) + "\n\n"
    result += "*🎙 Podcasts:*\n" + "\n".join(f"• {s}" for s in podcast_names) + "\n\n"
    result += "*✉️ Email newsletters:*\n" + "\n".join(f"• {s}" for s in email_senders)
    return result

def cmd_todo(text: str) -> str:
    """Add a new CIRRUS_NOTE item to the pending approvals queue manually.
    Usage: /todo <description of the work item>
    """
    text = text.strip()
    if not text:
        return "Usage: /todo <description>\nExample: /todo Add dark mode to digest emails"

    from datetime import date
    items = load_pending()
    new_item = {
        "type": "CIRRUS_NOTE",
        "detail": text,
        "source": f"manual:/todo ({date.today()})",
        "status": "pending"
    }
    # Session 35: attach a dev_spec so /todo items ride the Dev-Loop —
    # approving a Tier-1 /todo queues it for the nightly build; a Tier-0
    # source-add with a URL applies immediately on approval.
    try:
        import dev_loop
        new_item["dev_spec"] = dev_loop.make_spec(new_item, len(items) + 1)
    except Exception as e:
        log(f"/todo: make_spec failed (item still added): {e}")
    items.append(new_item)
    save_pending(items)
    log(f"/todo added: {text[:80]}")
    tier = (new_item.get("dev_spec") or {}).get("tier_name", "")
    return (f"✅ Added to work queue:\n_{text}_\n"
            + (f"_risk: {tier}_\n" if tier else "")
            + "\nView with /approve.")


def cmd_detail(arg: str) -> str:
    """Add more context to an existing pending item by keyword match.
    Usage: /detail <keyword> :: <extra context>
    Example: /detail reference extraction :: only happens on articles > 500 words
    """
    if "::" not in arg:
        return (
            "Usage: /detail <keyword> :: <extra context>\n"
            "Example: /detail cookie sync :: medium.com needs uid and sid cookies\n\n"
            "The keyword is matched against existing pending items."
        )

    keyword, extra = arg.split("::", 1)
    keyword = keyword.strip().lower()
    extra = extra.strip()

    if not keyword or not extra:
        return "Both keyword and extra context are required."

    items = load_pending()
    matched = [
        i for i, item in enumerate(items)
        if item.get("status") == "pending"
        and keyword in item.get("detail", "").lower()
    ]

    if not matched:
        return (
            f"❌ No pending item found matching: _{keyword}_\n"
            "Check spelling or use /approve to see current items."
        )

    if len(matched) > 3:
        previews = "\n".join(
            f"• {items[i]['detail'][:80]}" for i in matched[:5]
        )
        return (
            f"⚠️ Found {len(matched)} matching items — be more specific:\n{previews}"
        )

    updated = []
    for i in matched:
        original = items[i]["detail"]
        items[i]["detail"] = f"{original} — {extra}"
        updated.append(items[i]["detail"][:100])

    save_pending(items)
    log(f"/detail updated {len(matched)} item(s) matching '{keyword}'")

    result = "\n".join(f"• _{d}_" for d in updated)
    return f"✅ Updated {len(matched)} item(s):\n{result}"


def cmd_omit(arg: str) -> str:
    """Add a sender (address or substring) to config/email_omit.txt.

    cirrus_daily.py re-reads this file from scratch on every run (via
    load_omit_senders()), so no restart is needed — the next daily run will
    pick up the new entry.
    """
    sender = arg.strip()
    if not sender:
        return ("Usage: `/omit <sender email or substring>`\n\n"
                "Example: `/omit newsletter@spammydomain.com`")

    existing = []
    if EMAIL_OMIT_PATH.exists():
        existing = [l.strip() for l in EMAIL_OMIT_PATH.read_text().splitlines()]

    active = [l.lower() for l in existing if l and not l.startswith("#")]
    if sender.lower() in active:
        return f"`{sender}` is already on the omit list."

    EMAIL_OMIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(EMAIL_OMIT_PATH, "a") as f:
        # Ensure the new entry starts on its own line even if the file
        # doesn't currently end with a newline.
        if existing and existing[-1] != "":
            f.write("\n")
        f.write(f"{sender}\n")

    log(f"Added to email omit list: {sender}")
    return (f"🚫 Added `{sender}` to the email omit list.\n\n"
            f"Future emails whose From header contains this will be skipped "
            f"starting with tomorrow's daily run (or run /daily now to apply immediately).")

def cmd_omitlist() -> str:
    """Show the current contents of config/email_omit.txt (entries only)."""
    if not EMAIL_OMIT_PATH.exists():
        return "Email omit list is empty."

    entries = [l.strip() for l in EMAIL_OMIT_PATH.read_text().splitlines()
               if l.strip() and not l.strip().startswith("#")]

    if not entries:
        return "Email omit list is empty."

    msg = f"🚫 *Email Omit List* ({len(entries)})\n\n"
    msg += "\n".join(f"• `{e}`" for e in entries)
    msg += "\n\n_Add more with `/omit <sender>`._"
    return msg

def cmd_latest():
    latest = find_latest("daily-*.md")
    if not latest:
        return "No daily digest found yet."
    content = latest.read_text()
    # Return first 3000 chars
    preview = content[:3000]
    if len(content) > 3000:
        preview += "\n\n_...truncated. Check your email for the full digest._"
    return f"📄 *{latest.name}*\n\n{preview}"

def cmd_actions():
    latest = find_latest_action("daily-actions")
    if not latest:
        latest = find_latest_action("weekly-actions")
    if not latest:
        return "No action items found yet."
    content = latest.read_text()
    preview = content[:3000]
    if len(content) > 3000:
        preview += "\n\n_...truncated. Check your email for the full list._"
    return f"📋 *{latest.name}*\n\n{preview}"

def _open_proposals():
    """Proposals still AWAITING A DECISION — newest first, the SAME ordering
    cmd_proposals shows so `/accept N` lines up. Excludes anything already
    rejected, implemented, OR approved for implementation (a proposal whose
    Status has moved on no longer needs review), so the list stays actionable."""
    if not PROPOSALS_DIR.exists():
        return []
    open_ = []
    for f in sorted(PROPOSALS_DIR.glob("proposal-*.md"), reverse=True):
        content = f.read_text()
        if ("[x] Rejected" in content or
                "[x] Implemented and deployed" in content):
            continue
        m = re.search(r"\*\*Status:\*\*\s*(.+)", content)
        status = m.group(1).strip().lower() if m else ""
        if any(k in status for k in ("approved", "rejected", "implemented")):
            continue
        open_.append(f)
    return open_


def cmd_proposals():
    if not PROPOSALS_DIR.exists():
        return "No proposals generated yet."
    files = sorted(PROPOSALS_DIR.glob("proposal-*.md"), reverse=True)
    if not files:
        return "No proposals generated yet."

    pending = _open_proposals()
    done = len(files) - len(pending)

    if not pending:
        return (f"✅ No proposals awaiting review — all {done} proposal(s) are "
                f"handled (approved, implemented, or rejected).")

    msg = f"📝 *{len(pending)} Proposal(s) Awaiting Review*"
    if done:
        msg += f" _(+{done} handled)_"
    msg += "\n\n"
    for i, f in enumerate(pending[:10], 1):
        content = f.read_text()
        status_match = re.search(r"\*\*Status:\*\*\s*(.+)", content)
        status = status_match.group(1).strip() if status_match else "unknown"
        title_match = re.search(r"^#\s*Proposal:\s*(.+)", content, re.MULTILINE)
        title = title_match.group(1).strip() if title_match else f.stem
        msg += f"*{i}.* `{f.name}` — _{status}_\n  {title[:90]}\n\n"
    if len(pending) > 10:
        msg += f"_...and {len(pending) - 10} more. Check digests/proposals/ on CIRRUS._\n\n"
    msg += "_Accept one with_ `/accept <number>` _(e.g. `/accept 1`)._"
    return msg


def cmd_accept(arg: str) -> str:
    """Approve an open implementation proposal from Telegram — mirrors the
    admin API /admin/proposals/approve (Status -> 'approved for implementation')
    and checks the 'Reviewed by Buddy' box.
    Usage: `/accept <N>` (index from /proposals) or `/accept <proposal-name>`."""
    arg = (arg or "").strip()
    if not arg:
        return ("Usage: `/accept <number>` (from /proposals) or "
                "`/accept <proposal-name>`.")

    open_ = _open_proposals()
    if not open_:
        return "✅ No open proposals to accept."

    target = None
    if arg.isdigit():
        idx = int(arg)
        if 1 <= idx <= len(open_):
            target = open_[idx - 1]
        else:
            return (f"❌ No open proposal #{idx} — there are {len(open_)}. "
                    f"Use /proposals to see the list.")
    else:
        name = arg if arg.endswith(".md") else arg + ".md"
        exact = [f for f in open_ if f.name == name]
        if exact:
            target = exact[0]
        else:
            subs = [f for f in open_ if arg.lower() in f.name.lower()]
            if len(subs) == 1:
                target = subs[0]
            elif len(subs) > 1:
                return ("❌ Ambiguous — matches: "
                        + ", ".join(f.name for f in subs[:5])
                        + ". Use the number from /proposals instead.")

    if target is None:
        return (f"❌ No open proposal matches `{arg}`. "
                f"Use /proposals to list open ones.")

    content = target.read_text()
    if not re.search(r"\*\*Status:\*\*", content):
        return f"❌ `{target.name}` has no Status field — not accepting it blindly."
    updated = re.sub(r"\*\*Status:\*\*\s*.+",
                     "**Status:** approved for implementation", content, count=1)
    updated = updated.replace("- [ ] Reviewed by Buddy", "- [x] Reviewed by Buddy")
    target.write_text(updated)

    title_match = re.search(r"^#\s*Proposal:\s*(.+)", updated, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else target.stem
    return (f"✅ Accepted `{target.name}`\n{title[:120]}\n\n"
            f"_Status → approved for implementation._")


def _deferred_items(pending=None):
    """Parked items, in stable file order (so /revive N lines up with /deferred)."""
    if pending is None:
        pending = load_pending()
    return [p for p in pending if p.get("status") == "deferred"]


def cmd_deferred():
    deferred = _deferred_items()
    if not deferred:
        return "✅ No deferred (parked) items."
    msg = (f"🅿️ *{len(deferred)} Deferred / Parked Item(s)*\n"
           f"_Accepted-but-pending — not actionable yet, kept out of /approve._\n\n")
    for i, p in enumerate(deferred, 1):
        emoji = {"PULL_MODEL": "🤖", "INSTALL_PACKAGE": "📦", "ADD_SOURCE": "📡",
                 "CIRRUS_NOTE": "💡", "CAPABILITY_REQUEST": "🔑"}.get(p.get("type"), "•")
        msg += (f"{emoji} *{i}.* {p.get('detail', '')[:80]}\n"
                f"  _parked: {p.get('defer_reason', 'deferred')}_\n\n")
    msg += "_Revive with_ `/revive <N>` _or_ `/revive cumulus` _(all hardware)._"
    return msg


def _ensure_spec(item: dict, pending: list):
    """Give a revived item a dev_spec if it has none (S71).

    Parked items never got one: make_spec is only called on the propose path.
    Without it, approving a revived item is a SILENT no-op — execute_action only
    calls dev_agent.queue_append when dev_spec.tier == 1, so the item is
    accepted, reported as approved, and never builds. Same disease as the rest
    of the dev-loop: a dead end that looks like success.
    """
    if item.get("dev_spec"):
        return
    try:
        item["dev_spec"] = dev_loop.make_spec(item, len(pending) + 1)
    except Exception as e:
        log(f"revive: could not attach dev_spec (continuing): {e}")


def cmd_revive(arg: str) -> str:
    """Un-park a deferred item back into /approve.
    `/revive <N>` (index from /deferred) or `/revive cumulus` (all
    hardware/CUMULUS-blocked items — e.g. once CUMULUS is live)."""
    arg = (arg or "").strip().lower()
    pending = load_pending()
    deferred = _deferred_items(pending)
    if not deferred:
        return "No deferred (parked) items to revive."

    if arg in ("cumulus", "hardware"):
        revived = [p for p in deferred
                   if "hardware" in p.get("defer_reason", "").lower()
                   or "cumulus" in p.get("defer_reason", "").lower()]
        if not revived:
            return "No CUMULUS/hardware items are parked."
        for p in revived:
            p["status"] = "pending"
            p.pop("defer_reason", None)
            _ensure_spec(p, pending)
        save_pending(pending)
        return (f"♻️ Revived {len(revived)} CUMULUS/hardware item(s) — "
                f"they're back in /approve.")

    if arg.isdigit():
        idx = int(arg)
        if 1 <= idx <= len(deferred):
            p = deferred[idx - 1]
            p["status"] = "pending"
            p.pop("defer_reason", None)
            _ensure_spec(p, pending)
            save_pending(pending)
            return f"♻️ Revived — back in /approve:\n{p.get('detail', '')[:90]}"
        return (f"❌ No deferred item #{idx} — there are {len(deferred)}. "
                f"See /deferred.")

    return ("Usage: `/revive <N>` (from /deferred) or "
            "`/revive cumulus` (all hardware/CUMULUS items).")


def cmd_run_daily(chat_id):
    send_message(chat_id, "⏳ Running daily digest now... This may take a few minutes.")
    try:
        result = subprocess.run(
            ["python3", str(PROJECT_DIR / "cirrus_daily.py")],
            capture_output=True, text=True, timeout=600
        )
        if result.returncode == 0:
            return "✅ Daily digest complete! Check your email."
        else:
            return f"❌ Daily digest failed:\n```{result.stderr[-500]}```"
    except subprocess.TimeoutExpired:
        return "⏱ Daily digest timed out after 10 minutes."
    except Exception as e:
        return f"❌ Error: {e}"

def cmd_run_weekly(chat_id):
    send_message(chat_id, "⏳ Running weekly digest now... This may take 30-60 minutes due to podcast transcription.")
    try:
        result = subprocess.run(
            ["python3", str(PROJECT_DIR / "cirrus_digest.py")],
            capture_output=True, text=True, timeout=3600
        )
        if result.returncode == 0:
            return "✅ Weekly digest complete! Check your email."
        else:
            return f"❌ Weekly digest failed:\n```{result.stderr[-500]}```"
    except subprocess.TimeoutExpired:
        return "⏱ Weekly digest timed out after 60 minutes."
    except Exception as e:
        return f"❌ Error: {e}"

def _pull_model_background(model: str, chat_id: int):
    """Run ollama pull in background and notify when done."""
    log(f"Starting ollama pull: {model}")
    try:
        result = subprocess.run(
            ["ollama", "pull", model],
            capture_output=True, text=True, timeout=3600
        )
        if result.returncode == 0:
            send_message(chat_id, f"✅ Model pulled successfully: `{model}`")
            log(f"ollama pull complete: {model}")
        else:
            err = result.stderr[-300:] if result.stderr else "unknown error"
            send_message(chat_id, f"❌ Pull failed for `{model}`:\n```{err}```")
            log(f"ollama pull failed: {model} — {err}")
    except subprocess.TimeoutExpired:
        send_message(chat_id, f"⏱ Pull timed out after 60 minutes for `{model}`.")
        log(f"ollama pull timed out: {model}")
    except Exception as e:
        send_message(chat_id, f"❌ Pull error for `{model}`: {e}")
        log(f"ollama pull error: {model} — {e}")

def cmd_pullmodel(model: str, chat_id: int):
    if not model:
        return "Usage: /pullmodel <model>\nExample: `/pullmodel llama3.3:70b`\n\nSee available models at ollama.com/library"
    # Basic safety check — only allow word chars, colon, dot, hyphen
    if not re.match(r'^[\w\.\-:]+$', model):
        return f"❌ Invalid model name: `{model}`"
    send_message(chat_id,
        f"⏳ Starting pull for `{model}`...\n"
        f"This runs in the background — I'll notify you when it's done.\n"
        f"Large models (70b+) may take 20-40 minutes.")
    t = threading.Thread(target=_pull_model_background, args=(model, chat_id), daemon=True)
    t.start()
    return f"🔄 Pull started for `{model}`. You'll get a notification when it completes."

# ── Research Command ──────────────────────────────────────────────────────────

RESEARCH_DIR = OUTPUT_DIR / "research"

def _research_background(topic: str, chat_id: int):
    """Run a web research task in the background and reply when done.

    Reuses search_web / fetch_article_content from cirrus_daily.py, so it
    gets cookie injection (Medium/Substack access) and paywall logging
    automatically. Fetches up to 5 readable sources, summarizes with
    Gemini (fallback: local Ollama), saves a research file, replies in
    Telegram with the findings and the list of URLs visited.
    """
    try:
        import sys as _sys
        if str(PROJECT_DIR) not in _sys.path:
            _sys.path.insert(0, str(PROJECT_DIR))
        from cirrus_daily import search_web, fetch_article_content, is_article_url

        log(f"/research started: {topic}")
        urls = search_web(topic, max_results=8)
        if not urls:
            send_message(chat_id, f"❌ Research: web search returned no results for _{topic}_")
            return

        fetched, paywalled_urls = [], []
        for url in urls:
            if not is_article_url(url):
                continue
            content, paywalled = fetch_article_content(url)
            if paywalled:
                paywalled_urls.append(url)
            if len(content) > 300:
                fetched.append((url, content[:4000]))
            if len(fetched) >= 5:
                break

        if not fetched:
            send_message(chat_id,
                f"❌ Research: no readable sources found for _{topic}_.\n"
                + (f"🔒 {len(paywalled_urls)} hit paywalls." if paywalled_urls else ""))
            return

        sources_block = "\n\n".join(
            f"--- SOURCE {i}: {u} ---\n{c}" for i, (u, c) in enumerate(fetched, 1)
        )
        prompt = f"""You are CIRRUS, researching a topic requested by Buddy.

TOPIC: {topic}

Below are {len(fetched)} web sources fetched just now. Write a research brief with:
1. **Key Findings** — the most important specific facts, tools, models, or developments (cite sources as [1], [2], ...)
2. **Differing Views** — where sources disagree or emphasize different angles (skip if none)
3. **Actionable Takeaways** — 2-3 concrete next steps or things worth trying

Be specific — name tools, models, versions, numbers. Do not pad.

{sources_block}

Write the research brief now:"""

        body = None
        try:
            body = call_gemini(prompt, timeout=120)
            if body:
                log("/research summarized via Gemini")
        except Exception as e:
            log(f"/research Gemini error, falling back to Ollama: {e}")
        if not body:
            resp = requests.post(
                f"{OLLAMA_HOST}/api/generate",
                json={"model": MODEL, "system": knowledge_freshness.instruction(MODEL), "prompt": prompt, "stream": False,
                      "options": {"num_ctx": 16384}},
                timeout=600
            )
            resp.raise_for_status()
            body = resp.json().get("response", "").strip()

        # Save research file
        RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r'[^\w]+', '-', topic.lower()).strip('-')[:40]
        ts = datetime.now().strftime("%Y-%m-%d-%H%M")
        path = RESEARCH_DIR / f"research-{ts}-{slug}.md"
        sources_list = "\n".join(f"{i}. {u}" for i, (u, _) in enumerate(fetched, 1))
        path.write_text(
            f"# Research: {topic}\n\n**Date:** {ts}\n\n{body}\n\n"
            f"---\n\n## Sources Visited\n\n{sources_list}\n"
            + (f"\n## Paywalled (no access)\n\n"
               + "\n".join(f"- {u}" for u in paywalled_urls) + "\n"
               if paywalled_urls else "")
        )

        reply = f"🔎 *Research: {topic}*\n\n{body}\n\n*Sources:*\n{sources_list}"
        if paywalled_urls:
            reply += f"\n\n🔒 {len(paywalled_urls)} source(s) hit paywalls (logged)."
        reply += f"\n\n_Saved: {path.name}_"
        send_message(chat_id, reply)
        log(f"/research complete: {path.name}")
    except Exception as e:
        log(f"/research error: {e}")
        send_message(chat_id, f"❌ Research error: {e}")

def cmd_research(topic: str, chat_id: int) -> str:
    if not topic.strip():
        return ("Usage: /research <topic>\n"
                "Example: `/research best local coding models under 32B in 2026`")
    t = threading.Thread(target=_research_background,
                         args=(topic.strip(), chat_id), daemon=True)
    t.start()
    return (f"🔎 Researching: _{topic.strip()}_\n"
            f"Searching the web, fetching ~5 sources, summarizing... "
            f"I'll reply here when done (usually 2-5 minutes).")

# ── Approval System ───────────────────────────────────────────────────────────

PENDING_FILE = PROJECT_DIR / "config/pending_approvals.json"

# Junk detail guard: qwen emits "No specific action noted. → CIRRUS NOTE:"
# style non-items despite prompt instructions; these produced empty /approve
# entries (observed 2026-07-07, item 13 was blank after marker stripping).
_JUNK_DETAIL = re.compile(
    r'^\W*(none|n/?a|nothing|no\s+specific\s+action|no\s+action)', re.IGNORECASE
)

def _clean_detail(detail: str) -> str:
    """Strip dangling '→ CIRRUS NOTE:' / truncated '→ <source>' tails."""
    return re.sub(r'\s*(→|->)[^→]{0,40}$', '', detail).strip()

def _split_why(text: str):
    """Split a ' — WHY: <rationale>' tail off a note (added 2026-07-08).

    The extraction prompt asks qwen to justify every CIRRUS improvement
    note. Returns (detail, why); why is '' when absent so old-format
    notes keep working.
    """
    m = re.search(r'\s*[—–-]+\s*WHY\s*:\s*(.+)$', text, re.IGNORECASE)
    if not m:
        return text.strip(), ""
    return text[:m.start()].strip(), m.group(1).strip()[:200]

def _is_junk_detail(detail: str) -> bool:
    return len(detail) < 15 or bool(_JUNK_DETAIL.match(detail))

# Models CIRRUS already runs — never queue a "pull" for these (the digest
# keeps suggesting "Pull qwen2.5:72b to evaluate against qwen2.5:14b", i.e.
# pulling what we already have). Base names compared tag-insensitively.
# Refreshed from `ollama list`; update when the resident set changes.
_INSTALLED_MODELS = {
    "qwen2.5:72b", "qwen2.5:14b", "qwen2.5-coder:14b", "nomic-embed-text",
}
_INSTALLED_BASES = {m.split(":")[0].lower() for m in _INSTALLED_MODELS}

def _already_installed(model: str) -> bool:
    """True if a PULL_MODEL suggestion names a model we already run.

    Matches exact tag OR the base name when no better tag is offered, so
    'qwen2.5:72b', 'qwen2.5', and the bogus 'qwen2.5:76b' (a version that
    doesn't exist — treated as the qwen2.5 we already have) are all skipped.
    """
    m = model.strip().lower()
    if m in {x.lower() for x in _INSTALLED_MODELS}:
        return True
    base = m.split(":")[0]
    # Skip if it's just our resident family with no genuinely new variant.
    return base in _INSTALLED_BASES

def _pull_model_spec(line: str, match):
    """From a PULL_MODEL line, return (full_model_spec, why).

    group(1) truncates at the first space, dropping quant tags like
    'UD-Q2_K_XL:70B'. Re-extract the model text from the pull verb up to
    ' — WHY' / ' - WHY' / end, then split the WHY off the line.
    Added 2026-07-11.
    """
    body, why = _split_why(line)
    # Text after the pull verb (reuse the verb the pattern matched).
    tail = body[match.start(1) - 0:] if match.start(1) else body
    # From the model token onward, keep model-y chars, spaces, slashes.
    m = re.search(
        r"((?:qwen|llama|mistral|mixtral|gemma|deepseek|phi|glm|kimi|"
        r"minimax|granite|command|olmo|nemotron|smollm)[\w./:\-]*"
        r"(?:\s+[\w./:\-]*Q[\w./:\-]*|\s+UD[\w./:\-]*)?)", tail, re.IGNORECASE)
    spec = (m.group(1) if m else match.group(1)).strip()
    return spec, why

# ── /approve actionability filter (added 2026-07-08) ─────────────────────────
# Only escalate extracted notes that contain a concrete action approval would
# execute. Monitor-only notes ("Monitor X for updates"), placeholders ("no
# actionable items"), and tracking-redirect links (grounding-api-redirect /
# vertexaisearch) are logged and dropped at extraction time. This filter is
# ONLY applied to items parsed out of action files — manual /todo items never
# pass through extract_recommendations, so they are never filtered, and items
# already saved in pending_approvals.json are never removed by this.
_MONITOR_ONLY = re.compile(
    r'^\W*(monitor|watch|keep\s+an\s+eye|track|observe|'
    r'stay\s+(tuned|updated|informed)|'
    r'follow\s+(the\s+)?(news|updates?|developments?|progress|situation|story)|'
    r'await|wait\s+(for|and\s+see)|revisit|check\s+back)\b', re.IGNORECASE)
_PLACEHOLDER = re.compile(
    r'no\s+(actionable|new|specific|further)\s+'
    r'(items?|actions?|notes?|recommendations?|improvements?|suggestions?)|'
    r'nothing\s+(actionable|new|specific|to\s+(do|report|add|note))|'
    r'^\W*(tbd|placeholder|see\s+above|as\s+above)\b', re.IGNORECASE)
_TRACKING_URL = re.compile(r'grounding-api-redirect|vertexaisearch', re.IGNORECASE)
# Hosted/proprietary AI products can't be installed on CIRRUS (local Ollama
# only) — "Install GPT-5.6", "Implement Claude Cowork", "integrate Claude
# Science" etc. are extraction noise, not applicable self-improvements
# (added 2026-07-10 after 16 such items flooded the queue).
_HOSTED_PRODUCT = re.compile(
    r'\b(install|test|integrate|implement|adopt|deploy|use|try|run)\b'
    r'.{0,60}\b(gpt[-\s]?[\d.]|chatgpt|codex|claude|cowork|grok|gemini|'
    r'copilot|cursor|openai)', re.IGNORECASE)
# Vague strategy/review musings have no concrete step approval would execute.
_VAGUE_VERB = re.compile(
    r'^\W*(review|consider|explore|evaluate|assess|understand|research|'
    r'investigate|reevaluate|encourage|suggest|recommend)\b', re.IGNORECASE)
# "Install a tool/framework" without naming one; "tools similar to X";
# "include insights from <article>" — all noise shapes from 2026-07-10.
_NO_SPECIFIC_TOOL = re.compile(
    r'\b(install|add|build|implement|create)\b[^.]{0,30}'
    r'\ban?\s+(new\s+)?(tool|framework|solution|system|platform|mechanism)s?\b'
    r'|\b(tools?|features?|mechanisms?|solutions?)\s+similar\s+to\b'
    r'|\b(include|incorporate)\b.{0,30}\binsights?\b', re.IGNORECASE)
# Monitoring wishlist phrased mid-sentence ("add X to the list of tools to
# monitor", "update config to include monitoring") — _MONITOR_ONLY only
# matches at the start of the detail.
_MONITOR_TAIL = re.compile(
    r'\bto\s+(the\s+list\s+of\s+)?(tools\s+to\s+)?(monitor|watch|track)\b'
    r'|\binclude\s+monitoring\b', re.IGNORECASE)

# S75, Buddy 2026-08-24. _MONITOR_TAIL matches the PURPOSE clause, not the
# action — so "Add RSS source 'AI Security Podcast' TO MONITOR agent security
# trends" was thrown out as a wishlist even though it names a concrete,
# reversible change with a specific target. That is why the dev-loop ran 31
# candidates through the gate in a week and shipped none, and why it has built
# twice in fifteen days: the digest's improvement notes are almost entirely
# "add feed X" / "pull model Y", and every one of them ends in a purpose clause.
#
# Adding a source or pulling a named model IS an action: it has a definite
# target, it either succeeds or fails, and it is trivially undone. So a
# concrete, NAMED source/model change is exempted from the purpose-clause
# rejection. The target must be real — a quoted name, a URL, or a model:tag —
# so "add a source to monitor things" is still refused, and _FAKE_IDENTIFIER
# still catches invented ones.
_CONCRETE_SOURCE_ACTION = re.compile(
    r'\b(add|append|register|subscribe(?:\s+to)?)\b[^.]{0,60}'
    r'\b(rss|feed|podcast|newsletter|source|sources\.json)\b'
    r'|\b(ollama\s+pull|pull)\b\s+[\w.\-]+:[\w.\-]+'
    r'|\badd\b[^.]{0,40}\bto\s+sources\.json\b', re.IGNORECASE)
_NAMED_TARGET = re.compile(
    r'"[^"]{2,}"|\'[^\']{2,}\'|https?://\S+|\b[\w.\-]+:[\w.\-]+\b'
    r'|\b[\w-]+\.(com|org|net|io|ai|dev|fm|xml)\b', re.IGNORECASE)


def _is_concrete_source_change(detail: str) -> bool:
    """A named source/model change is an action, not a monitoring wish."""
    return bool(_CONCRETE_SOURCE_ACTION.search(detail or "")
                and _NAMED_TARGET.search(detail or ""))

# Hallucinated/placeholder identifiers the summarizer invents when the source
# was vague: "deepseek:model-x:size-y", "<name>", "example.com", "foo". A fake
# tag can never be pulled/added, so these are pure queue noise (2026-07-15).
_FAKE_IDENTIFIER = re.compile(
    r'\bmodel-[a-z0-9]\b|\bsize-[a-z0-9]\b|:model-|:size-|<[a-z_ ]+>|'
    r'\bexample\.(com|org|net)\b|\bfoo(bar)?\b|\bplaceholder\b|'
    r'\byour[-_ ](model|feed|source|url)\b', re.IGNORECASE)

def _non_english_ratio(text: str) -> float:
    """Fraction of letters outside ASCII — catches qwen language drift."""
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for c in letters if ord(c) > 127) / len(letters)

def _skip_reason(item: dict) -> str:
    """Why an extracted item should NOT enter the /approve queue ('' = keep)."""
    detail = item.get("detail", "")
    combined = f"{detail} {item.get('source_line', '')}"
    if _TRACKING_URL.search(combined):
        return "tracking-redirect URL"
    if _FAKE_IDENTIFIER.search(combined):
        return "placeholder/hallucinated identifier"
    # ^\W* in the regex skips leading bullets/arrows/bold markers, so the
    # check works on both the cleaned detail and the raw source line.
    if _MONITOR_ONLY.match(detail) or _MONITOR_ONLY.match(item.get("source_line", "")):
        return "monitor-only"
    if _PLACEHOLDER.search(detail):
        return "placeholder"
    if _HOSTED_PRODUCT.search(detail):
        return "hosted product (CIRRUS runs local Ollama models only)"
    if _VAGUE_VERB.match(detail):
        return "vague verb — no concrete step"
    if _NO_SPECIFIC_TOOL.search(detail):
        return "no specific tool/source named"
    if _MONITOR_TAIL.search(detail) and not _is_concrete_source_change(detail):
        return "monitoring wishlist — news is not an action"
    if (_non_english_ratio(detail) > 0.15
            or _non_english_ratio(item.get("why", "")) > 0.3):
        return "non-English output (model drift)"
    return ""

# ── Deferred / parked items (accepted-but-pending) ────────────────────────────
# Items that pass the quality filter but can't be ACTED ON yet: blocked on
# CUMULUS/hardware, hedged behind a condition, or a source add with no feed URL
# to apply. These are parked as status="deferred" so they drop out of /approve
# without being lost — see /deferred and /revive.
_DEFER_HARDWARE = re.compile(
    r'\b(\d+\s*gb\b|\d+\s*tb\b|unified memory|memory to\b|larger[- ]cap|'
    r'\bssd\b|\bnvme\b|disk space|storage capacity|\bdgx\b|cumulus)\b',
    re.IGNORECASE)
_DEFER_CONDITIONAL = re.compile(
    r'\b(if needed|if necessary|if available|if it (becomes|requires|fits)|'
    r'once it fits|once available|once (fully )?(open[- ]?sourced?|released|public|out)|'
    r'when (available|it fits|released|(fully )?open[- ]?sourced?|public)|'
    r'after (its |the )?(public )?release|as needed)\b',
    re.IGNORECASE)

def defer_reason(item: dict) -> str:
    """Why an item can't be acted on yet → park as 'deferred' rather than
    clutter /approve. '' = actionable now."""
    detail = item.get("detail", "")
    blob = f"{detail} {item.get('source_line', '')}"
    if _DEFER_HARDWARE.search(blob):
        return "hardware / CUMULUS-blocked"
    if _DEFER_CONDITIONAL.search(blob):
        return "conditional — not needed yet"
    if (item.get("type") == "ADD_SOURCE"
            or re.search(r'\b(rss|feed|source)\b', detail, re.IGNORECASE)):
        if not re.search(r'https?://', blob):
            return "source add — needs a feed URL"
    return ""

# ── Hallucination guard (verify_reason) ───────────────────────────────────────
# The local model periodically invents plausible-sounding package/model names
# ("asciitermdraw-bench", "Kimi:frontier-level", "ATSInfer software") or
# re-suggests things already installed. This second pass verifies install/pull
# suggestions before they reach /approve. PyPI checks FAIL OPEN (network error →
# keep) so a real item is never dropped on a blip.
_PKG_INSTALL_RX = re.compile(
    r'install\b[^.]*?[`"\']([a-zA-Z0-9][a-zA-Z0-9._-]{1,40})[`"\']'
    r'|install\b[^.]*?\b([a-zA-Z0-9][a-zA-Z0-9._-]{1,40})\s+(?:python\s+)?'
    r'(?:package|module|library)\b'
    r'|pip\s+install\s+([a-zA-Z0-9][a-zA-Z0-9._-]{1,40})',
    re.IGNORECASE)
_VAGUE_INSTALL_RX = re.compile(
    r'\binstall\b[^.]*\b(tools?|plugins?|software|solutions?)\b', re.IGNORECASE)
_MODEL_MARKETING_RX = re.compile(
    r'\b(frontier|level|advanced|best|sota|cutting|next-?gen|flagship|state-of)\b',
    re.IGNORECASE)
# x86 / non-ARM CPU hardware — never applicable: CIRRUS is Apple Silicon (M4 Max,
# ARM) and CUMULUS is a DGX Spark (ARM). NVIDIA/CUDA/GPU are deliberately NOT
# matched here (CUMULUS is CUDA-capable, so those may be relevant). Catches items
# like "Install Intel Xeon 6 family support updates".
_X86_HARDWARE_RX = re.compile(
    r'\b(intel|xeon|pentium|celeron|core\s+i[3579]|'
    r'x86[-_ ]?64|x86|amd64|ryzen|epyc|threadripper|'
    r'sapphire\s+rapids|granite\s+rapids|emerald\s+rapids|raptor\s+lake)\b',
    re.IGNORECASE)
# Closed / API-only models — CANNOT be pulled into local Ollama (Anthropic, OpenAI,
# Google, xAI). Only fires alongside a pull/download/self-host intent, so it won't
# drop legit tool items (e.g. "Claude Code usage tips"). Catches category errors
# like "Pull Fable 5 from Anthropic".
_CLOSED_MODEL_RX = re.compile(
    r'\b(claude|fable\s*\d|chatgpt|gpt-?[0-9]|gemini|bard|grok|copilot|'
    r'dall-?e|anthropic|openai)\b', re.IGNORECASE)
_PULL_INTENT_RX = re.compile(
    r'\b(pull|download|self-host|host (it |them )?locally|'
    r'run (it |them )?locally|deploy (it |them )?locally|weights)\b', re.IGNORECASE)

def _pypi_exists(pkg: str):
    """True/False if pkg is on PyPI; None on network error (fail OPEN)."""
    try:
        r = requests.get(f"https://pypi.org/pypi/{pkg}/json",
                         timeout=6, headers={"User-Agent": "CIRRUS-digest/1.0"})
        if r.status_code == 200:
            return True
        if r.status_code == 404:
            return False
        return None
    except Exception:
        return None

def _pkg_name(item: dict) -> str:
    m = _PKG_INSTALL_RX.search(item.get("detail", ""))
    if not m:
        return ""
    name = next((g for g in m.groups() if g), "")
    return re.sub(r'[`"\']', "", name).strip().lower()

def verify_reason(item: dict) -> str:
    """Second-pass guard: '' = keep, else the drop reason."""
    detail = item.get("detail", "")
    itype = item.get("type", "")
    # 0) x86 / foreign-CPU hardware notes — never applicable (CIRRUS = Apple
    #    Silicon/ARM, CUMULUS = DGX Spark/ARM). Catches "Install Intel Xeon 6 …",
    #    AMD/Ryzen/EPYC, x86 updates, etc. (NVIDIA/CUDA are NOT matched.) Scoped to
    #    exclude PULL_MODEL/ADD_SOURCE so a legit Intel-published model
    #    (hf.co/intel/…) or news source is never dropped by mistake.
    if itype not in ("PULL_MODEL", "ADD_SOURCE") and _X86_HARDWARE_RX.search(detail):
        return "x86/foreign hardware — CIRRUS is Apple Silicon (ARM), CUMULUS is ARM"
    # 0b) Closed/API-only models (Anthropic/OpenAI/Google/xAI) can't be pulled into
    #     Ollama. Only drops when paired with a pull/download/self-host intent, so
    #     legit Claude-tool items survive. Catches "Pull Fable 5 from Anthropic".
    if _CLOSED_MODEL_RX.search(detail) and _PULL_INTENT_RX.search(detail):
        return "API-only model — Anthropic/OpenAI/etc. can't be pulled into Ollama"
    # 1) PULL_MODEL with a bad namespace or marketing/adjective tag → not a real
    #    Ollama ref. Real refs are 'family[:tag]' (no slash) or 'hf.co/user/repo'.
    if itype == "PULL_MODEL":
        name = detail.split(":", 1)[0]
        if "/" in name and not name.lower().startswith("hf.co/"):
            return "PULL_MODEL: unrecognized namespace, not an Ollama library tag"
        tag = detail.split(":", 1)[1] if ":" in detail else ""
        if _MODEL_MARKETING_RX.search(tag) or (tag.strip() and " " in tag.strip()):
            return "PULL_MODEL: marketing tag, not a real Ollama ref"
    # 2) Package install → must exist on PyPI and not already be installed.
    pkg = _pkg_name(item)
    if pkg:
        try:
            import importlib.util
            if importlib.util.find_spec(pkg.replace("-", "_")) is not None:
                return f"package '{pkg}' already installed"
        except Exception:
            pass
        if _pypi_exists(pkg) is False:
            return f"package '{pkg}' not found on PyPI (likely hallucinated)"
    # 3) Generic 'install tools/plugins/software' with no specific named product.
    if (_VAGUE_INSTALL_RX.search(detail) and not pkg
            and not re.search(r'[`"\'][A-Za-z0-9._-]{2,}[`"\']', detail)):
        return "vague install — no specific tool/package named"
    return ""

def extract_recommendations(actions_file: Path) -> list:
    """Parse action items file and extract actionable recommendations.

    Each item carries `source` (the actions file it came from, which names
    the digest date) and `added` (date extracted) so /approve can show
    where and when every recommendation originated.
    """
    content = actions_file.read_text()
    recommendations = []
    added_date = datetime.now().strftime("%Y-%m-%d")

    # Look for patterns indicating actionable items
    patterns = [
        # Open-weights families runnable via Ollama — extended 2026-07-10 so
        # model-upgrade suggestions from any major family get typed correctly.
        (r"(?:pull|download|install|upgrade|switch to)\s+"
         r"((?:qwen|llama|mistral|mixtral|gemma|deepseek|phi|glm|kimi|"
         r"minimax|granite|command|olmo|nemotron|smollm)[\w\.\-:]*)", "PULL_MODEL"),
        (r"(?:add|subscribe|monitor|follow)\s+(?:source|feed|newsletter|podcast)?[:\s]+([^\n]+)", "ADD_SOURCE"),
        (r"pip\s+install\s+([\w\-]+)", "INSTALL_PACKAGE"),
        (r"→\s*CIRRUS NOTE:\s*([^\n]+)", "CIRRUS_NOTE"),
    ]

    seen = set()
    for line in content.split("\n"):
        line = line.strip()
        if not line:
            continue
        for pattern, action_type in patterns:
            match = re.search(pattern, line, re.IGNORECASE)
            if match:
                if action_type == "PULL_MODEL":
                    # Capture the FULL model spec (incl. quant tag after a
                    # space, e.g. "DeepSeek-V4-Flash UD-Q2_K_XL:70B") and the
                    # WHY from the whole line — group(1) stops at the space.
                    # Added 2026-07-11.
                    raw, why = _pull_model_spec(line, match)
                    detail = _clean_detail(raw[:80])
                    if _is_junk_detail(detail) or _already_installed(detail):
                        continue
                else:
                    raw, why = _split_why(match.group(1).strip())
                    detail = _clean_detail(raw[:100])
                    if _is_junk_detail(detail):
                        continue
                key = f"{action_type}:{detail}"
                if key not in seen:
                    seen.add(key)
                    recommendations.append({
                        "type": action_type,
                        "detail": detail,
                        "why": why,
                        "source_line": line[:120],
                        "source": actions_file.name,
                        "added": added_date,
                        "status": "pending"
                    })

    # Also pick up self-improvement style suggestions from the CIRRUS notes
    # section. extract_actions.py asks the LLM to write this section but the
    # exact heading varies ("CIRRUS Improvement Notes", "Cirrus Notes", etc.)
    # and the "→ CIRRUS NOTE:" prefix is rarely reproduced verbatim.
    # Match any section whose heading contains "cirrus" OR "improvement" OR
    # "action" (but NOT "recommendations" alone — those are general reading
    # takeaways that flooded /approve with low-relevance items).
    # Pick up bullet lines under those sections as CIRRUS_NOTE items.
    CIRRUS_SECTIONS = re.compile(
        r'\b(cirrus|improvement|action\s*item)\b', re.IGNORECASE
    )
    SKIP_SECTIONS = re.compile(r'^recommendations?$', re.IGNORECASE)

    current_section = None
    for line in content.split("\n"):
        stripped = line.strip()
        if re.match(r'^#{1,3}\s+', stripped):
            heading = re.sub(r'^#{1,3}\s+', '', stripped).strip()
            if CIRRUS_SECTIONS.search(heading) and not SKIP_SECTIONS.match(heading):
                current_section = "CIRRUS"
            else:
                current_section = None
            continue
        if current_section == "CIRRUS" and stripped.startswith("- "):
            # Handle bold-label bullets:  - **Label**: rest text
            # and plain bullets:          - Plain text here
            # Skip "Source:" citation lines.
            bold_match = re.match(r"-\s*\*\*(.+?)\*\*:?\s*(.*)", stripped)
            if bold_match:
                label = bold_match.group(1).strip()
                rest = bold_match.group(2).strip()
                if label.lower() == "source":
                    continue  # citation, not a recommendation
                if label.lower() in ("suggestion", "note", "task", "description"):
                    raw = rest
                else:
                    raw = label + (" — " + rest if rest else "")
            else:
                # Plain bullet — strip the leading "- " and any trailing source ref
                raw = re.sub(r'\s*\(Source:.*?\)\s*$', '', stripped[2:]).strip()
                # Skip source-attribution lines: "Source: X" or "*Source*: X"
                if re.match(r'\*?source\*?\s*:', raw, re.IGNORECASE):
                    continue

            # Split the WHY rationale off BEFORE truncating, so long
            # rationales don't get chopped mid-sentence (added 2026-07-08).
            raw, why = _split_why(raw)
            item_type = "CIRRUS_NOTE"
            cap = re.match(r'^\W*CAPABILITY\s*:\s*(.+)$', raw, re.IGNORECASE)
            if cap:
                item_type = "CAPABILITY_REQUEST"
                raw = cap.group(1).strip()
            detail = _clean_detail(raw[:150])
            if not detail or _is_junk_detail(detail):
                continue
            key = f"{item_type}:{detail}"
            if key not in seen:
                seen.add(key)
                recommendations.append({
                    "type": item_type,
                    "detail": detail,
                    "why": why,
                    "source_line": stripped[:160],
                    "source": actions_file.name,
                    "added": added_date,
                    "status": "pending"
                })

    # Actionability filter: log-and-drop non-actionable extracted items so
    # they never reach the /approve queue (see _skip_reason above).
    actionable = []
    for item in recommendations:
        reason = _skip_reason(item) or verify_reason(item)
        if reason:
            log(f"/approve filter: dropped ({reason}): {item['detail'][:80]}")
        else:
            actionable.append(item)
    return actionable

def _norm_tokens(text: str) -> set:
    """Meaningful lowercase words (3+ chars) for similarity comparison."""
    return set(re.findall(r'[a-z]{3,}', text.lower()))

def is_duplicate_detail(detail: str, existing: list, threshold: float = 0.65) -> bool:
    """Fuzzy-match a new recommendation against existing item details.

    qwen re-suggests the same ideas across days in slightly different
    wording, so exact-string dedup isn't enough — and once Buddy rejects
    an item, its reworded twin would re-enter /approve the next day.
    Token-overlap ratio (intersection / smaller set) >= threshold counts
    as duplicate. Compared against ALL tracked items regardless of status,
    so rejected ideas stay rejected.
    """
    tokens = _norm_tokens(detail)
    if not tokens:
        return False
    for other in existing:
        other_tokens = _norm_tokens(other)
        if not other_tokens:
            continue
        overlap = len(tokens & other_tokens) / min(len(tokens), len(other_tokens))
        if overlap >= threshold:
            return True
    return False

def load_pending() -> list:
    if PENDING_FILE.exists():
        with open(PENDING_FILE) as f:
            return json.load(f)
    return []

def save_pending(items: list):
    with open(PENDING_FILE, "w") as f:
        json.dump(items, f, indent=2)

# ── Proposal generation (3b) ────────────────────────────────────────────────

PROJECT_CONTEXT = """CIRRUS is an AI digest system running on a Mac Studio M4 Max (macOS Tahoe).
Project directory: ~/projects/cirrus-digest/

Key components:
- cirrus_digest.py: fetches RSS/web/podcast sources, summarizes with Ollama (qwen2.5:72b),
  writes digests/daily-YYYY-MM-DD.md and digests/weekly-*.md
- extract_actions.py: parses digests into digests/actions/daily-actions-*.md /
  weekly-actions-*.md with sections: ACTION ITEMS, RECOMMENDATIONS,
  CIRRUS IMPROVEMENT NOTES, INTERESTING TOOLS/MODELS, FOLLOW-UP READING
- cirrus_bot.py: Telegram bot for remote control (/status, /disk, /daily, /weekly,
  /sources, /latest, /actions, /approve, /knowledge, /ask)
- cirrus_rag.py: RAG knowledge base over past digests, used by /ask
- config/sources.json (RSS/podcast sources), config/credentials.json (secrets,
  not in git), config/pending_approvals.json (approval queue)
- launchd jobs: com.cirrus.bot, com.cirrus.daily (7am), com.cirrus.digest
  (Sunday 7am weekly), com.cirrus.api (Flask API on port 5001)
- All code lives in git (budweiss/cirrus-digest, gitleaks pre-commit hook).
  Deploy flow: edit -> scp to CIRRUS -> git add/commit/push -> launchctl
  kickstart -k gui/$(id -u)/<job-label> to restart the relevant service.
"""

CONVENTIONS_PATH = PROJECT_DIR / "CIRRUS-CONVENTIONS.md"

def load_current_sources_block() -> str:
    """Fresh inventory of everything CIRRUS already monitors, injected into
    proposal prompts so the generator never proposes re-adding an existing
    source (observed 2026-07-07: proposal suggested VentureBeat AI, which
    was already in sources.json). Re-reads sources.json on every call so
    it's always current without a bot restart."""
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        lines = ["CURRENTLY MONITORED SOURCES — CIRRUS already has these. "
                 "Do NOT propose adding any of them (or close variants) again:"]
        for s in cfg.get("web_sources", []):
            lines.append(f"- [{s.get('type', '?')}] {s.get('name', '?')} — {s.get('rss', '')}")
        pods = [p.get("name", "?") for p in cfg.get("podcasts", [])]
        if pods:
            lines.append("- [podcasts] " + ", ".join(pods))
        senders = cfg.get("email", {}).get("senders", [])
        if senders:
            lines.append("- [email sender allowlist] " + ", ".join(senders))
        kws = cfg.get("email", {}).get("keywords", [])
        if kws:
            lines.append("- [digest keywords] " + ", ".join(kws))
        return "\n".join(lines)
    except Exception as e:
        log(f"load_current_sources_block error: {e}")
        return ""

def load_conventions() -> str:
    """Load CIRRUS-CONVENTIONS.md (ground-truth architecture facts) so
    proposal generation is grounded in the real codebase instead of
    generic patterns. Returns "" if the file isn't present."""
    try:
        return CONVENTIONS_PATH.read_text().strip()
    except Exception:
        return ""

def next_proposal_path() -> Path:
    """Return the next proposal-YYYY-MM-DD-N.md path for today."""
    PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    existing = sorted(PROPOSALS_DIR.glob(f"proposal-{today}-*.md"))
    n = len(existing) + 1
    return PROPOSALS_DIR / f"proposal-{today}-{n}.md"

def has_open_duplicate_recommendation(detail: str) -> bool:
    """True if an OPEN proposal already carries the SAME Source recommendation.
    Dedupe guard (S396): repeated digest runs carrying an identical
    recommendation each spawned their own proposal file — 9 pending turned out
    to be 3 ideas x 3 same-day duplicate runs. Same status-opening rules as
    _open_proposals: rejected/implemented/approved proposals are closed and do
    NOT block regeneration."""
    detail_norm = " ".join(str(detail).split())
    for f in PROPOSALS_DIR.glob("proposal-*.md"):
        try:
            content = f.read_text()
        except OSError:
            continue
        m = re.search(r"\*\*Source recommendation:\*\*\s*(.+)", content)
        if not m or " ".join(m.group(1).split()) != detail_norm:
            continue
        sm = re.search(r"\*\*Status:\*\*\s*(.+)", content)
        status = sm.group(1).strip().lower() if sm else ""
        if "[x] Rejected" in content or "[x] Implemented and deployed" in content:
            continue
        if any(k in status for k in ("approved", "rejected", "implemented")):
            continue
        return True
    return False

def generate_proposal(item: dict) -> Path:
    """Ask the local LLM to draft a scoped implementation proposal for an
    approved CIRRUS_NOTE recommendation, and save it for human review.
    Returns None (writes nothing) when an open proposal with the same
    Source recommendation already exists.
    Does NOT modify or deploy any code itself."""
    detail = item["detail"]
    if has_open_duplicate_recommendation(detail):
        log("generate_proposal: open proposal with identical Source "
            "recommendation already exists — skipping duplicate generation")
        return None
    source_line = item.get("source_line", "")
    origin = item.get("source", "")
    added = item.get("added", "")

    conventions = load_conventions()
    conventions_block = (
        f"\nThe following conventions document is ground truth for this "
        f"project — any proposal that contradicts it (wrong framework, "
        f"wrong scheduling mechanism, etc.) is not a fit:\n\n{conventions}\n"
        if conventions else ""
    )
    sources_block = load_current_sources_block()
    if sources_block:
        conventions_block += f"\n{sources_block}\n"

    prompt = f"""{PROJECT_CONTEXT}
{conventions_block}
A self-improvement recommendation was extracted from a recent digest and approved by Buddy for further consideration:

RECOMMENDATION: {detail}
SOURCE CONTEXT: {source_line}
ORIGIN: {origin or "unknown"} (extracted {added or "date unknown"})

Write a concrete, scoped implementation proposal for applying this recommendation to the CIRRUS project above. Be specific:
1. Which file(s) would need to change
2. What the change would do, in plain terms
3. A rough sketch of the code/config change (pseudocode or a short snippet is fine — this is a proposal, not final code)
4. Risks or things to verify before deploying

Hard requirements:
- COMPLETE all three sections — never stop after a heading. The code sketch and Risks section are mandatory.
- Strictly follow the conventions document above: correct file paths, no new frameworks, no new scheduling mechanisms, prefer small additive changes.
- BEFORE proposing to add a source, check whether it already appears in the conventions/source list — if it may already be monitored, say so and propose verification instead.
- If the recommendation duplicates an obvious existing capability, recommend rejection.

If the recommendation is too vague, too broad, or not realistically actionable for this specific project, say so honestly instead of inventing a change — a "no good fit yet" verdict is a valid and useful proposal.

Respond in markdown with these headings: ## Analysis, ## Proposed Change, ## Risks / Things to Verify"""

    # Try Gemini first (faster, higher quality); fall back to local Ollama.
    body = None
    try:
        body = call_gemini(prompt, timeout=120)
        if body:
            log("Proposal generated via Gemini")
    except Exception as e:
        log(f"Gemini proposal error, falling back to Ollama: {e}")
    if not body:
        try:
            resp = requests.post(
                f"{OLLAMA_HOST}/api/generate",
                json={"model": MODEL, "system": knowledge_freshness.instruction(MODEL), "prompt": prompt, "stream": False,
                      "options": {"num_ctx": 8192}},
                timeout=300
            )
            resp.raise_for_status()
            body = resp.json().get("response", "").strip()
            if body:
                log("Proposal generated via Ollama (Gemini fallback)")
        except Exception as e:
            body = f"_(LLM error generating proposal — fill in manually: {e})_"

    today = datetime.now().strftime("%Y-%m-%d")
    path = next_proposal_path()
    content = f"""# Proposal: {detail[:80]}

**Date generated:** {today}
**Status:** pending review
**Source recommendation:** {detail}
**Source context:** {source_line}

---

{body}

---

## Review Checklist
- [ ] Reviewed by Buddy
- [ ] Reviewed by Claude (Cowork)
- [ ] Implemented and deployed
- [ ] Rejected (not a good fit)
"""
    path.write_text(content)
    log(f"Generated proposal: {path.name}")
    # Notify Buddy in Telegram so proposals don't pile up unnoticed between
    # Cowork sessions. Sends directly to ALLOWED_ID (Buddy's private chat).
    try:
        send_alert(ALLOWED_ID,
            f"📝 *New proposal generated:* `{path.name}`\n\n"
            f"_{detail[:150]}_\n\n"
            f"Review with `/proposals` or in your next Cowork session.")
    except Exception as e:
        log(f"Proposal notification error: {e}")
    return path

def execute_action(item: dict) -> str:
    """Execute an approved action on CIRRUS."""
    action_type = item["type"]
    detail = item["detail"]

    if action_type == "PULL_MODEL":
        log(f"Executing: ollama pull {detail}")
        result = subprocess.run(
            ["ollama", "pull", detail],
            capture_output=True, text=True, timeout=600
        )
        if result.returncode == 0:
            return f"✅ Model `{detail}` pulled successfully"
        else:
            return f"❌ Failed to pull `{detail}`: {result.stderr[:200]}"

    elif action_type == "INSTALL_PACKAGE":
        log(f"Executing: pip3 install {detail}")
        result = subprocess.run(
            ["pip3", "install", detail],
            capture_output=True, text=True, timeout=120
        )
        if result.returncode == 0:
            return f"✅ Package `{detail}` installed successfully"
        else:
            return f"❌ Failed to install `{detail}`: {result.stderr[:200]}"

    elif action_type == "ADD_SOURCE":
        # Executable since 2026-07-08: validate the feed and add it to the
        # sources overlay (config/sources.local.json). The overlay is merged
        # by cirrus_daily at load and is deliberately OUTSIDE git so deploy
        # pulls never clobber bot-approved additions.
        url_match = re.search(r'https?://[^\s`\'")\]]+', f"{detail} {item.get('source_line', '')}")
        if not url_match:
            return (f"ℹ️ Source suggestion noted: `{detail}` — no feed URL found to "
                    f"validate. Add manually via sources.json, or /research the feed URL.")
        url = url_match.group(0)
        try:
            resp = requests.get(url, timeout=20,
                                headers={"User-Agent": "CIRRUS-digest/1.0"})
            head = resp.text[:2000].lower()
            if resp.status_code != 200 or not ("<rss" in head or "<feed" in head or "<?xml" in head):
                return (f"⚠️ `{url}` responded but doesn't look like an RSS/Atom feed "
                        f"(status {resp.status_code}). Noted, not added.")
        except Exception as e:
            return f"⚠️ Could not validate feed `{url}`: {e}. Noted, not added."
        overlay_path = PROJECT_DIR / "config/sources.local.json"
        try:
            overlay = json.loads(overlay_path.read_text()) if overlay_path.exists() else []
        except Exception:
            overlay = []
        if any(s.get("rss") == url for s in overlay):
            return f"ℹ️ Feed already in the overlay: `{url}`"
        overlay.append({
            "name": detail[:60],
            "rss": url,
            "type": "blog",
            "added_by": "approve",
            "added": datetime.now().strftime("%Y-%m-%d"),
        })
        overlay_path.write_text(json.dumps(overlay, indent=2) + "\n")
        log(f"ADD_SOURCE: validated and added {url} to sources overlay")
        return (f"✅ Feed validated and added to sources overlay: `{url}`\n"
                f"Included in the next digest run. ({len(overlay)} overlay source(s) total.)")

    elif action_type == "CAPABILITY_REQUEST":
        # Dev-Loop Phase 3: Tier-1 items go to the nightly build queue —
        # the CIRRUS-hosted dev agent builds+tests them, then asks for a
        # one-tap `ship N`. (Tier-2 / unclassified fall through to a ticket.)
        if (item.get("dev_spec") or {}).get("tier") == 1:
            try:
                import dev_agent
                dev_agent.queue_append(item)
                log(f"CAPABILITY_REQUEST queued for dev-loop build: {detail[:80]}")
                return (f"🔧 Queued for the *nightly Dev-Loop build* (Tier 1).\n"
                        f"CIRRUS will build + dry-run test it tonight, then ask "
                        f"you to `ship` or `discard`.")
            except Exception as e:
                log(f"dev-loop queue failed (falling back to ticket): {e}")
        # A change that needs Buddy's permission/hardware/software/access.
        # Approval = a build ticket for the next Claude Cowork session.
        tickets = ACTIONS_DIR / "capability-approved.md"
        with open(tickets, "a") as f:
            f.write(f"\n## {datetime.now().strftime('%Y-%m-%d %H:%M')} — APPROVED\n"
                    f"- **Request:** {detail}\n"
                    + (f"- **Why:** {item.get('why')}\n" if item.get("why") else "")
                    + f"- **Source:** {item.get('source', '?')}\n")
        log(f"CAPABILITY_REQUEST approved: {detail[:80]}")
        return (f"🔑 Capability request approved and logged to `{tickets.name}`.\n"
                f"It will be designed and built with Claude in the next Cowork session.")

    elif action_type == "CIRRUS_NOTE":
        # Session 35: Tier-0 note WITH a feed URL = a source add in disguise —
        # execute it directly through the validated ADD_SOURCE path instead of
        # drafting a prose proposal (reversible: overlay, outside git).
        if ((item.get("dev_spec") or {}).get("tier") == 0
                and re.search(r'https?://', f"{detail} {item.get('source_line','')}")):
            return execute_action({**item, "type": "ADD_SOURCE"})
        # Dev-Loop Phase 3: Tier-1 notes are buildable code changes — queue
        # them for the nightly dev agent instead of drafting a prose proposal.
        if (item.get("dev_spec") or {}).get("tier") == 1:
            try:
                import dev_agent
                dev_agent.queue_append(item)
                log(f"CIRRUS_NOTE queued for dev-loop build: {detail[:80]}")
                return (f"🔧 Queued for the *nightly Dev-Loop build* (Tier 1).\n"
                        f"CIRRUS will build + dry-run test it tonight, then ask "
                        f"you to `ship` or `discard`.")
            except Exception as e:
                log(f"dev-loop queue failed (falling back to proposal): {e}")
        try:
            path = generate_proposal(item)
            if path is None:
                return ("ℹ️ Skipped: an open proposal for this exact "
                        "recommendation already exists. Review it with "
                        "`/proposals` — no duplicate file created.")
            return (f"📝 Proposal drafted: `{path.name}`\n"
                    f"Saved to `digests/proposals/` — review with Claude next Cowork session. "
                    f"No code was changed.")
        except Exception as e:
            return f"⚠️ CIRRUS note logged, but proposal generation failed: {e}"

    elif action_type in ("TEST_GAP", "BUG_FIX"):
        # S81 THE FRONT DOOR. dev_findings.py proposes findings under these two
        # types, and without this branch approving one printed "Unknown action
        # type" and queued NOTHING -- a silent no-op at the exact moment Buddy
        # thought he had approved a build. Found before the first approval, by
        # reading the dispatch rather than trusting it.
        #
        # NOT hoisted to a blanket "any Tier-1 dev_spec gets queued" at the top
        # of this function, tempting as that is: PULL_MODEL is also Tier 1 and
        # must pull a model, not try to build code. The dispatch is about HOW to
        # execute, so a new type needs a branch, not a shortcut.
        #
        # dev_findings.selftest asserts every type it emits appears here, so
        # adding a collector with a new type fails a test instead of failing
        # silently at approval time.
        if (item.get("dev_spec") or {}).get("tier") == 1:
            try:
                import dev_agent
                dev_agent.queue_append(item)
                log(f"{action_type} queued for dev-loop build: {detail[:80]}")
                return (f"🔧 Queued for the *nightly Dev-Loop build* (Tier 1).\n"
                        f"CIRRUS will build + test it tonight, then ask you to "
                        f"`ship` or `discard`.")
            except Exception as e:
                log(f"dev-loop queue failed for {action_type}: {e}")
                return (f"⚠️ Could not queue this finding for the build: {e}\n"
                        f"It is still in /approve; nothing was lost.")
        return (f"⚠️ This finding is not Tier 1 "
                f"(tier {(item.get('dev_spec') or {}).get('tier')}), so it is not "
                f"auto-buildable. Left for a Cowork session.")

    return f"⚠️ Unknown action type: {action_type}"

def cmd_knowledge():
    """Show RAG knowledge base stats."""
    try:
        from cirrus_rag import kb_stats
        stats = kb_stats()
        return f"""🧠 *CIRRUS Knowledge Base*

*Total chunks indexed:* {stats['total_chunks']}
*Files indexed:* {stats['total_files']} ({stats['weekly_digests']} weekly, {stats['daily_digests']} daily)
*Vector dimensions:* {stats['vector_shape'][1] if len(stats['vector_shape']) > 1 else 0}
*Storage size:* {stats['kb_size_mb']} MB

CIRRUS uses this memory to connect dots across past digests when summarizing new content."""
    except Exception as e:
        return f"❌ Knowledge base error: {e}"

import request_telemetry

@request_telemetry.measured
def cmd_ask(question: str) -> str:
    """Answer a question using the agent tool loop (if Claude API key present)
    or RAG memory + Ollama with external fallback chain.

    Priority:
    1. Claude API tool loop  — can call live system tools (speedtest, disk, etc.)
    2. RAG + local Ollama    — answers from past digest knowledge
    3. External fallback     — Gemini → Grok → Claude for general knowledge
    """
    # Calculate only explicit numeric questions, before retrieval or any model.
    # A full-match parser preserves all unrelated /ask routing and permissions.
    from verified_calculation import answer as calculate_answer
    calculated = calculate_answer(question)
    if calculated is not None:
        request_telemetry.mark('ready_harness')
        return "🧮 *CIRRUS Calculation*\n\n" + calculated
    try:
        # ── 1. Claude API tool loop ───────────────────────────────────────────
        # Load RAG context first — useful even for tool-loop questions
        from cirrus_rag import retrieve
        results = retrieve(question, top_k=3)
        context = "\n\n".join([f"[{r['date']}]: {r['text']}" for r in results]) if results else ""
        sources_note = f"\n\n_Sources: {', '.join(sorted(set(r['date'] for r in results)))}_" if results else ""
        deflected = ""  # kept as a last resort if every later tier fails

        try:
            import sys as _sys
            _tools_dir = str(Path.home() / "projects/cirrus-digest/tools")
            if _tools_dir not in _sys.path:
                _sys.path.insert(0, _tools_dir)
            from registry import ask_with_tools, CLAUDE_API_KEY
            if CLAUDE_API_KEY:
                request_telemetry.mark('tool_loop_attempt')
                tool_answer, tool_model = ask_with_tools(question, context=context)
                if tool_answer and not is_deflection(tool_answer):
                    request_telemetry.mark('ready_unknown')
                    log(f"/ask answered via Claude tool loop ({tool_model})")
                    return (
                        f"🛠️ *CIRRUS Agent Answer*\n\n{tool_answer}"
                        f"{sources_note}"
                    )
                elif tool_answer:
                    deflected = f"🛠️ *CIRRUS Agent Answer*\n\n{tool_answer}{sources_note}"
                    log(f"/ask tool loop uncertain, falling through to Gemini: {tool_answer[:80]!r}")
        except Exception as e:
            log(f"/ask tool loop unavailable: {e}")

        # ── 2. RAG + local Ollama ─────────────────────────────────────────────
        prompt = f"""You are CIRRUS, an AI assistant with memory of past digests.

Answer the following question using only the past digest knowledge provided below.
Be concise and specific. If the knowledge doesn't contain enough information, say so.

PAST KNOWLEDGE:
{context if context else "(no relevant past knowledge found)"}

QUESTION: {question}

Answer:"""

        answer = ""
        try:
            request_telemetry.mark('local_attempt')
            started = time.monotonic()
            resp = requests.post(
                f"{OLLAMA_HOST}/api/generate",
                json={"model": MODEL, "system": knowledge_freshness.instruction(MODEL), "prompt": prompt, "stream": False,
                      "options": {"num_ctx": 8192}},
                timeout=120
            )
            resp.raise_for_status()
            data = resp.json()
            answer = data.get("response", "").strip()
            if _B is not None:
                _B.record_call(CREDS, 'ollama', data.get('model', MODEL), len(prompt), len(answer),
                    task='cirrus_bot:ask-local', in_tok=data.get('prompt_eval_count'), out_tok=data.get('eval_count'),
                    num_ctx=8192, **_B.response_metrics(data, time.monotonic()-started))
        except Exception as e:
            log(f"Ollama /ask error: {e}")

        if not is_deflection(answer):
            request_telemetry.mark('ready_local')
            request_telemetry.capture_quality(question, context, answer, data.get('model'), OLLAMA_HOST, MODEL)
            return f"🧠 *CIRRUS Memory Answer*\n\n{answer}{sources_note}"

        # ── 3. External fallback chain ────────────────────────────────────────
        fallback_prompt = (
            f"Background context from past digests (may or may not be relevant "
            f"to the question):\n\n{context}\n\n"
            f"Question: {question}\n\n"
            f"Answer directly and concisely from relevant evidence. State when current "
            f"facts cannot be verified; older background is not current evidence."
            if context else
            f"Question: {question}\n\nAnswer directly and concisely. State when current facts cannot be verified."
        )
        request_telemetry.mark('cloud_escalation')
        fb_answer, fb_name = ask_with_fallback(fallback_prompt)
        if fb_answer:
            request_telemetry.mark('ready_cloud')
            return (f"🧠 *CIRRUS Answer (via {fb_name} fallback)*\n\n{fb_answer}"
                    f"{sources_note}\n\n_Local model was uncertain — escalated to {fb_name}._")

        if deflected:
            return deflected
        if answer:
            return f"🧠 *CIRRUS Memory Answer*\n\n{answer}{sources_note}"
        if not results:
            return "No relevant past knowledge found for that question, and no fallback LLM is configured/available."
        return "❌ Local model gave no answer, and no fallback LLM is configured/available."
    except Exception as e:
        return f"❌ Error: {e}"

def cmd_approve(chat_id):
    """Scan latest action items and present pending recommendations."""
    # Load existing pending (includes already-approved/rejected history)
    pending = load_pending()

    # Always re-scan the latest action files for new recommendations and
    # merge in anything not already tracked (deduped by type+detail).
    # Previously this only ran when `pending` was completely empty, so once
    # any item (even an old approved/rejected one) existed in the file, new
    # recommendations from later digests were never picked up.
    existing_keys = {f"{p['type']}:{p['detail']}" for p in pending}
    existing_details = [p.get("detail", "") for p in pending]
    skipped_dupes = 0
    for prefix in ["daily-actions", "weekly-actions"]:
        latest = find_latest_action(prefix)
        if latest:
            for item in extract_recommendations(latest):
                key = f"{item['type']}:{item['detail']}"
                if key in existing_keys:
                    continue
                # Fuzzy dedup: reworded twins of anything already tracked
                # (pending, approved, OR rejected) never re-enter the queue.
                if is_duplicate_detail(item["detail"], existing_details):
                    skipped_dupes += 1
                    log(f"Skipping near-duplicate recommendation: {item['detail'][:70]}")
                    continue
                # Park items that can't be acted on yet (CUMULUS/hardware,
                # conditional, or a source add with no URL) so they never
                # clutter the active /approve list — see /deferred, /revive.
                dr = defer_reason(item)
                if dr:
                    item["status"] = "deferred"
                    item["defer_reason"] = dr
                pending.append(item)
                existing_keys.add(key)
                existing_details.append(item["detail"])
    if skipped_dupes:
        log(f"/approve merge: skipped {skipped_dupes} near-duplicate(s)")

    save_pending(pending)

    active = [p for p in pending if p.get("status", "pending") == "pending"]

    if not active:
        return "✅ No pending recommendations to review."

    msg = f"📋 *{len(active)} Pending Recommendations*\n\nReply with the number to approve, or `reject N` to reject:\n\n"
    for i, item in enumerate(active, 1):
        emoji = {"PULL_MODEL": "🤖", "INSTALL_PACKAGE": "📦", "ADD_SOURCE": "📡",
                 "CIRRUS_NOTE": "💡", "CAPABILITY_REQUEST": "🔑"}.get(item["type"], "•")
        msg += f"{emoji} *{i}. {item['type']}*\n`{item['detail']}`\n"
        # Dev-Loop: show the risk tier so Tier-1 (buildable tonight) items
        # are recognizable at a glance in the morning review.
        spec = item.get("dev_spec") or {}
        if spec.get("tier_name"):
            msg += f"_risk: {spec['tier_name']}_\n"
        if item.get("why"):
            msg += f"_why: {item['why']}_\n"
        src = item.get("source", "")
        added = item.get("added", "")
        if src or added:
            parts = [p for p in (src, added) if p]
            msg += f"_from: {' — '.join(parts)}_\n"
        msg += "\n"

    msg += "_Reply: `approve 1` or `reject 2` or `approve all` or `reject all`_"
    return msg

def handle_approval_reply(text: str, chat_id: str) -> str:
    """Handle approve/reject replies."""
    pending = load_pending()
    active = [p for p in pending if p.get("status", "pending") == "pending"]

    if not active:
        return "No pending items to approve."

    text = text.strip().lower()

    if text == "reject all":
        for item in active:
            item["status"] = "rejected"
        save_pending(pending)
        return f"❌ Rejected all {len(active)} pending items."

    if text == "approve all":
        note_count = sum(1 for item in active if item["type"] == "CIRRUS_NOTE")
        if note_count:
            # S92: said "via qwen2.5:72b". MODEL is read from sources.json
            # (qwen2.5:14b on CIRRUS) and has been for some time, so this told
            # Buddy the wrong model every time — and once the 72B was deleted it
            # named a model the box does not have. Report the model actually used.
            send_message(chat_id, f"⏳ Approving {len(active)} items, including {note_count} CIRRUS notes — "
                                   f"each note drafts a proposal via {MODEL}, this may take several minutes total...")
        results = []
        for item in active:
            item["status"] = "approved"
            result = execute_action(item)
            results.append(result)
        save_pending(pending)
        return "Results:\n" + "\n".join(results)

    match = re.match(r"(approve|reject)\s+(\d+)", text)
    if match:
        action = match.group(1)
        idx = int(match.group(2)) - 1
        if 0 <= idx < len(active):
            item = active[idx]
            item["status"] = "approved" if action == "approve" else "rejected"
            save_pending(pending)
            if action == "approve":
                if item["type"] == "CIRRUS_NOTE":
                    send_message(chat_id, f"⏳ Drafting implementation proposal via {MODEL} — this can take a couple minutes...")
                return execute_action(item)
            else:
                return f"❌ Rejected: `{item['detail']}`"
        else:
            return f"Invalid number. Choose 1-{len(active)}."

    return "Use: `approve 1`, `reject 2`, or `approve all`"

# ── Bot Loop ──────────────────────────────────────────────────────────────────

def handle_message(message, chat_id):
    text = message.get("text", "").strip()
    cmd  = text.lower().split()[0] if text else ""
    if cmd in ("/netstatus", "/incidents", "/controls", "/block", "/pause", "/resume"):
        import bot_network_controls
        return bot_network_controls.handle(message, chat_id, ALLOWED_ID)
    if cmd in ("/work", "/workpublic", "/reply", "/workstatus"):
        import bot_workflow
        return bot_workflow.handle(message, chat_id, root=PROJECT_DIR, allowed_id=ALLOWED_ID)

    # Normalize a leading "/" so "/approve 8" behaves the same as "approve 8".
    # Without this, "/approve 8" matched the "/approve" branch below (which
    # ignores any extra words) and just re-displayed the list instead of
    # approving item 8.
    normalized = text.lstrip("/").strip()

    if cmd == "/help":
        return cmd_help()
    elif cmd == "/status":
        return cmd_status()
    elif cmd == "/disk":
        return cmd_disk()
    elif cmd == "/sources":
        return cmd_sources()
    elif cmd == "/latest":
        return cmd_latest()
    elif cmd == "/actions":
        return cmd_actions()
    elif cmd == "/daily":
        return cmd_run_daily(chat_id)
    elif cmd == "/weekly":
        return cmd_run_weekly(chat_id)
    elif cmd == "/approve" and len(text.split()) == 1:
        return cmd_approve(chat_id)
    elif cmd == "/builds":
        try:
            import dev_agent
            from contract_pins import note
            # S560: dev_agent.py is itself pinned, so the warning is added here.
            pins = [f"{i}. {note(b.get('files') or [])}"
                    for i, b in enumerate(dev_agent.awaiting(), 1) if note(b.get("files") or [])]
            return "\n".join([dev_agent.list_builds_text()] + pins)
        except Exception as e:
            return f"❌ dev-loop unavailable: {e}"
    elif cmd == "/proposals":
        return cmd_proposals()
    elif cmd == "/accept":
        arg = " ".join(text.split()[1:])
        return cmd_accept(arg)
    elif cmd == "/deferred":
        return cmd_deferred()
    elif cmd == "/revive":
        arg = " ".join(text.split()[1:])
        return cmd_revive(arg)
    elif cmd == "/knowledge":
        return cmd_knowledge()
    elif cmd == "/todo":
        item = " ".join(text.split()[1:])
        return cmd_todo(item)
    elif cmd == "/detail":
        arg = " ".join(text.split()[1:])
        return cmd_detail(arg)
    elif cmd == "/ask":
        question = " ".join(text.split()[1:])
        if not question:
            return "Usage: /ask <your question>"
        return cmd_ask(question)
    elif cmd == "/research":
        topic = " ".join(text.split()[1:])
        return cmd_research(topic, chat_id)
    elif cmd == "/pullmodel":
        model = " ".join(text.split()[1:]).strip()
        return cmd_pullmodel(model, chat_id)
    elif cmd == "/omit":
        sender = " ".join(text.split()[1:])
        return cmd_omit(sender)
    elif cmd == "/omitlist":
        return cmd_omitlist()
    elif re.match(r"^(approve|reject)(\s+(\d+|all))?$", normalized, re.IGNORECASE):
        return handle_approval_reply(normalized, chat_id)
    elif re.match(r"^(ship|discard|unhold)\s+\d+$", normalized, re.IGNORECASE):
        # Dev-Loop Phase 3 one-tap: deploy, drop, or override-hold a tested build.
        try:
            import dev_agent
            verb, num = normalized.split()
            verb = verb.lower()
            if verb == "ship":
                send_message(chat_id, "🚀 Shipping — snapshot, rebase, push, "
                                      "pull, verify. ~1 min...")
                from contract_pins import note
                rows = dev_agent.awaiting()
                pin = note(rows[int(num) - 1].get("files") or []) if 0 < int(num) <= len(rows) else ""
                result = dev_agent.ship(int(num))
                # S560: a shipped pinned file has just shut its route here.
                if pin and "shipped" in result:
                    result += f"\n{pin}. Ask a Cowork session to deploy-all and requalify."
                return result
            if verb == "unhold":
                return dev_agent.unhold(int(num))
            return dev_agent.discard(int(num))
        except Exception as e:
            return f"❌ dev-loop error: {e}"
    else:
        return "Unknown command. Type /help to see available commands."

def run_bot():
    log("=== CIRRUS Telegram Bot Starting ===")
    log(f"Allowed user ID: {ALLOWED_ID}")

    offset = 0
    import bot_workflow
    def workflow_notice(chat_id, text):
        # Plain text, one attempt per part: a timeout is not proof that Telegram
        # did not deliver it. Saved answers can always be retrieved using
        # /workstatus. S382: a long answer is SENT IN PARTS (tg_parts), not
        # silently clipped at 3900 chars — the tail of the answer was
        # previously lost with no marker at all.
        parts = tg_parts(text)
        return bool(parts and all(
            api_call("sendMessage", {"chat_id": chat_id, "text": part}).get("ok")
            for part in parts))
    bot_workflow.kick(PROJECT_DIR, CREDS, workflow_notice)
    while True:
        try:
            result = api_call("getUpdates", {"offset": offset, "timeout": 30})
            updates = result.get("result", [])

            for update in updates:
                message = update.get("message", {})
                words = message.get("text", "").strip().split(maxsplit=1)
                workflow_update = bool(words and words[0].lower() in bot_workflow.COMMANDS)
                if not message:
                    offset = update["update_id"] + 1
                    continue

                chat_id = message.get("chat", {}).get("id")
                user_id = message.get("from", {}).get("id")
                text    = message.get("text", "")

                # Security check — only respond to Buddy
                if user_id != ALLOWED_ID:
                    offset = update["update_id"] + 1
                    log(f"Ignored message from unauthorized user: {user_id}")
                    continue

                from telegram_handoff import forward as forward_supervisor
                if forward_supervisor(update, ALLOWED_ID):
                    offset = update["update_id"] + 1
                    continue

                # S653: a voice message is transcribed on this host and answered
                # by the typed /ask handler; the words are never logged.
                if message.get("voice"):
                    import telegram_voice
                    log("Voice message received")
                    telegram_voice.handle(
                        message, chat_id, allowed_id=ALLOWED_ID, token=BOT_TOKEN,
                        api_call=api_call, send_text=lambda t: send_message(chat_id, t),
                        ask=lambda q: handle_message({**message, "text": "/ask " + q}, chat_id),
                        log=log, host=NODE_NAME)
                    offset = update["update_id"] + 1
                    continue
                if message.get("video_note"):
                    import telegram_voice
                    log("Video message received; sent the microphone hint")
                    offset = update["update_id"] + 1
                    send_message(chat_id, telegram_voice.VIDEO_HINT)
                    continue

                if workflow_update:
                    log(f"Workflow command received ({len(text)} characters)")
                else:
                    log(f"Command from {user_id}: {text}")
                response = handle_message(message, chat_id)
                # A workflow update is acknowledged only after durable intake.
                # Redelivery across a crash uses its message ID to deduplicate.
                offset = update["update_id"] + 1
                send_message(chat_id, response)
                bot_workflow.kick(PROJECT_DIR, CREDS, workflow_notice)

            # MacBook watchdog staleness check (Session 35) — cheap, ~15 min
            try:
                check_heartbeats()
                bot_workflow.kick(PROJECT_DIR, CREDS, workflow_notice)
            except Exception as e:
                log(f"heartbeat check error: {e}")

        except KeyboardInterrupt:
            log("Bot stopped.")
            break
        except Exception as e:
            log(f"Bot error: {e}")
            time.sleep(5)

@request_telemetry.no_recording
def selftest() -> bool:
    """Exercise this module's pure decision-making functions with explicit
    inputs and expected outputs. Touches no network, no Telegram API, no
    Ollama, or live configuration. Temporary files exercise the usage ledger.
    Prints a summary and returns True iff every check passed — used by
    `python3 cirrus_bot.py --selftest` (see __main__), which dev_agent's
    gate 2 runs for this file.
    """
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))

    # split_for_telegram: short text passes through unchanged; long text
    # splits into chunks that each respect the requested max_len.
    check("split_short", split_for_telegram("hello") == ["hello"])
    long_text = "line\n" * 2000
    chunks = split_for_telegram(long_text, max_len=100)
    check("split_long_multiple", len(chunks) > 1)
    check("split_long_within_limit", all(len(c) <= 100 for c in chunks))

    # S168: the API error line carries Telegram's own reason when it gave one
    check("api_error_line includes the description",
          "can't parse entities" in _api_error_line(
              "sendMessage", Exception("HTTP Error 400"),
              {"description": "Bad Request: can't parse entities"}))
    check("api_error_line has no dangling separator when there is none",
          _api_error_line("sendMessage", Exception("HTTP Error 400"), {})
          .endswith("HTTP Error 400"))
    check("api_error_line tolerates a non-dict body",
          "HTTP Error 400" in _api_error_line("sendMessage",
                                              Exception("HTTP Error 400"), None))

    # is_uncertain: empty/short/hedging answers are uncertain; a confident
    # factual answer is not.
    check("uncertain_empty", is_uncertain("") is True)
    check("uncertain_short", is_uncertain("ok") is True)
    check("uncertain_dontknow",
          is_uncertain("I don't know the answer to that question.") is True)
    check("uncertain_confident",
          is_uncertain("The capital of France is Paris, a city in Europe.") is False)
    check("uncertain_curly_apostrophe", is_uncertain("I don’t know that one, sorry.") is True)

    # S654: real tool-loop replies from 2026-11-17 that sent Buddy to websites.
    for _n, _t in enumerate([
            "I don't have a tool available to look up sunrise times. However, you can:\n"
            "1. **Check a weather website** like weather.gov or timeanddate.com",
            "I don't have a tool to look up sunrise times, and this information isn't "
            "something I can reliably retrieve from my background knowledge.",
            "I don’t have a tool available to look up sunrise times or weather data.",
            "I'm not able to make real-time web searches. Visit timeanddate.com.",
            "My available tools are limited to checking the CIRRUS home server system."]):
        check(f"deflection_{_n}", is_deflection(_t))
    for _n, _t in enumerate([
            "CIRRUS has **733 GB of free disk space** available.",
            "The capital of France is **Paris**.",
            "Download speed is 940 Mbps; you can check again later with /status.",
            "Sunrise in Hatfield, PA tomorrow is 6:51 AM EST (timeanddate.com)."]):
        check(f"not_deflection_{_n}", not is_deflection(_t))

    # S654 wiring: a deflecting tool-loop reply reaches the search-grounded
    # fallback; if every fallback fails, the tool reply is still returned.
    import types as _types
    _q = "When is sunrise tomorrow in Hatfield, PA?"
    _mods = {k: sys.modules.get(k) for k in ("registry", "cirrus_rag")}
    _fns = (globals()["ask_with_fallback"], requests.post)
    try:
        sys.modules["registry"] = _types.SimpleNamespace(
            CLAUDE_API_KEY="selftest", ask_with_tools=lambda q, context="": (
                "I don't have a tool available to look up sunrise times.", "selftest"))
        sys.modules["cirrus_rag"] = _types.SimpleNamespace(retrieve=lambda q, top_k=3: [])
        def _no_ollama(*a, **k):
            raise OSError("no local model in selftest")
        requests.post = _no_ollama
        globals()["ask_with_fallback"] = lambda p: ("Sunrise is at 6:51 AM EST.", "Gemini")
        check("deflected_tool_answer_escalates", "6:51 AM" in cmd_ask(_q))
        globals()["ask_with_fallback"] = lambda p: (None, None)
        check("deflected_tool_answer_kept_if_fallbacks_fail", "look up sunrise" in cmd_ask(_q))
    finally:
        globals()["ask_with_fallback"], requests.post = _fns
        for _k, _m in _mods.items():
            if _m is None:
                sys.modules.pop(_k, None)
            else:
                sys.modules[_k] = _m

    # _already_installed: exact tag, bare family name, and a genuinely
    # different model.
    check("installed_exact", _already_installed("qwen2.5:72b") is True)
    check("installed_base", _already_installed("qwen2.5") is True)
    check("installed_not", _already_installed("llama3.3:70b") is False)

    # _clean_detail / _split_why: dangling arrow tails stripped; WHY split
    # off when present, absent when not.
    check("clean_detail_arrow",
          _clean_detail("Add feature X → CIRRUS NOTE: source") == "Add feature X")
    check("clean_detail_plain", _clean_detail("Plain detail") == "Plain detail")
    d, w = _split_why("Do the thing — WHY: because reasons")
    check("split_why_detail", d == "Do the thing")
    check("split_why_reason", w == "because reasons")
    d2, w2 = _split_why("No why here")
    check("split_why_absent_detail", d2 == "No why here")
    check("split_why_absent_reason", w2 == "")

    # _skip_reason: monitor-only wishlist dropped; a concrete named source
    # add kept; a hosted-product suggestion dropped.
    check("skip_monitor",
          _skip_reason({"detail": "Monitor AI safety developments", "source_line": ""}) != "")
    check("skip_keep_concrete",
          _skip_reason({"detail": 'Add RSS source "AI Weekly" at https://aiweekly.co/feed',
                        "source_line": ""}) == "")
    check("skip_hosted",
          _skip_reason({"detail": "Install ChatGPT for coding help", "source_line": ""}) != "")

    # defer_reason: hardware-blocked item parked; a named, actionable pull
    # is not.
    check("defer_hardware",
          defer_reason({"detail": "Requires 128GB unified memory", "source_line": ""}) != "")
    check("defer_actionable",
          defer_reason({"detail": "Pull qwen3:8b now", "source_line": "",
                        "type": "PULL_MODEL"}) == "")

    # is_duplicate_detail: reworded twin recognized; unrelated text is not.
    check("dup_true",
          is_duplicate_detail("add rss feed for security news",
                              ["Add RSS feed for security news updates"]) is True)
    check("dup_false",
          is_duplicate_detail("completely unrelated topic here",
                              ["Add RSS feed for security news"]) is False)

    # ── S135: the three cloud helpers ledger their REAL usage (step 6b). ──────
    # requests.post is stubbed with each provider's response shape; the ledger
    # and pricing are a tempfile injected through the same creds block the boxes
    # use (T32); the inverse -- recording OFF writes nothing -- is checked too,
    # because a hook that fires always or never both look fine from one side.
    if _B is not None:
        import tempfile as _tf, shutil as _sh
        _td = _tf.mkdtemp(prefix="cirrus-bot-selftest-")
        _led = os.path.join(_td, "ledger.jsonl")
        _pr = os.path.join(_td, "pricing.json")
        with open(_pr, "w") as _f:
            json.dump({"models": {GEMINI_MODEL: {"in": 1.0, "out": 1.0},
                                  GROK_MODEL: {"in": 1.0, "out": 1.0},
                                  CLAUDE_MODEL: {"in": 1.0, "out": 1.0}}}, _f)
        _tc = {"llm_budget": {"pricing_path": _pr, "ledger_path": _led, "box": "selftest"}}

        class _Resp:
            def __init__(self, payload): self._p = payload
            def raise_for_status(self): pass
            def json(self): return self._p

        _payloads = {
            "generativelanguage": {"candidates": [{"content": {"parts": [{"text": "g"}]}}],
                                   "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 7}},
            "api.x.ai": {"choices": [{"message": {"content": "x"}}],
                         "usage": {"prompt_tokens": 13, "completion_tokens": 5}},
            "api.anthropic.com": {"content": [{"type": "text", "text": "c"}],
                                  "usage": {"input_tokens": 17, "output_tokens": 3}},
        }

        def _fake_post(url, *a, **k):
            for key, p in _payloads.items():
                if key in url:
                    return _Resp(p)
            raise AssertionError("selftest: unexpected url " + url)

        def _rows():
            return [json.loads(l) for l in open(_led)] if os.path.exists(_led) else []

        def _row(task, key):
            return next((r.get(key) for r in _rows() if r.get("task") == task), None)

        _saved = (requests.post, CREDS, GEMINI_API_KEY, GROK_API_KEY, ANTHROPIC_API_KEY)
        requests.post = _fake_post
        globals()["CREDS"] = _tc
        globals().update(GEMINI_API_KEY="k", GROK_API_KEY="k", ANTHROPIC_API_KEY="k")
        try:
            _g, _x, _c = call_gemini("p"), call_grok("p"), call_claude("p")
            check("ledger_helpers_still_return_text", (_g, _x, _c) == ("g", "x", "c"))
            check("ledger_three_rows_one_per_helper", len(_rows()) == 3)
            check("ledger_gemini_REAL_usage", _row("cirrus_bot:gemini", "in_tok") == 11
                  and _row("cirrus_bot:gemini", "out_tok") == 7)
            check("ledger_grok_REAL_usage", _row("cirrus_bot:grok", "in_tok") == 13
                  and _row("cirrus_bot:grok", "out_tok") == 5)
            check("ledger_claude_REAL_usage", _row("cirrus_bot:claude", "in_tok") == 17
                  and _row("cirrus_bot:claude", "out_tok") == 3)
            check("ledger_names_the_configured_models_and_box",
                  {r.get("model") for r in _rows()} == {GEMINI_MODEL, GROK_MODEL, CLAUDE_MODEL}
                  and all(r.get("box") == "selftest" for r in _rows()))
            with _B.recording(False):
                call_gemini("p"); call_grok("p"); call_claude("p")
            check("ledger_recording_off_writes_nothing_T77", len(_rows()) == 3)
        finally:
            requests.post = _saved[0]
            globals()["CREDS"] = _saved[1]
            globals().update(GEMINI_API_KEY=_saved[2], GROK_API_KEY=_saved[3],
                             ANTHROPIC_API_KEY=_saved[4])
            _sh.rmtree(_td, ignore_errors=True)

    failed = [name for name, ok in checks if not ok]
    if failed:
        print(f"SELFTEST FAILED ({len(failed)}/{len(checks)}): {failed}")
        return False
    print(f"SELFTEST OK: {len(checks)} checks passed")
    return True


if __name__ == "__main__":
    # S83: this was a bare run_bot(), so ANY argument was silently ignored and
    # the LIVE bot started anyway. On 2026-08-24 something ran
    # `python3 cirrus_bot.py selftest` — this module has no selftest — and the
    # result was a SECOND bot long-polling getUpdates on the same token as the
    # launchd-owned one. The two 409-Conflicted each other for four days and
    # wrote ~290k "HTTP Error 409: Conflict" lines that no monitor read; while
    # it ran, which instance served a Telegram command was a race.
    #
    # dev_agent's S81 argument guard stops the DEV LOOP invoking it that way.
    # This stops everything else, because the failure is not "the dev loop did
    # a wrong thing" — it is that starting a production service is this file's
    # response to input it does not understand. The one exception is
    # --selftest, added so gate 2 has something real to run against this file.
    import sys as _sys
    if len(_sys.argv) > 1:
        if _sys.argv[1] == "--selftest":
            raise SystemExit(0 if selftest() else 1)
        print("cirrus_bot.py takes no arguments except --selftest — running "
              "it any other way starts the LIVE Telegram bot, and a second "
              "instance will 409-Conflict the real one. Refusing: %s" % " ".join(_sys.argv[1:]))
        raise SystemExit(2)
    # S653: one log line per start naming this host's voice engines, plus a
    # one-word speech probe in the service's own context. Kept out of run_bot
    # so tests that extract run_bot neither need threading nor run a voice.
    import telegram_voice
    threading.Thread(target=lambda: log("Voice: " + telegram_voice.engines() + "; "
                                        + telegram_voice.probe()), daemon=True).start()
    run_bot()
