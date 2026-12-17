"""CUMULUS supervisor agent (B1) — v1 run-loop.

Cheap deterministic heartbeat every HEARTBEAT_INTERVAL_SEC (no LLM call, see
heartbeat.py). Once a day (after DAILY_CHECK_HOUR) OR immediately if the
heartbeat finds a new or retryable incident, escalates to a claude-agent-sdk reasoning pass
with the tool registry (tools.py) so it can investigate, act within
TIER_AUTO, and notify. Every reasoning-pass call is gated by budget.py's
$150/month cap (CUMULUS.md sec 3) — when the cap is hit, no LLM call is made and
a deterministic-only Telegram note is sent instead.

Confirmed live against claude-agent-sdk 0.2.137 (S63 smoke test): tool
names are exposed to the model as mcp__<server>__<tool>, permission_mode
"bypassPermissions" is required since there's no human to approve a prompt,
and ResultMessage.total_cost_usd gives the real spend per call directly —
no need to compute it from token counts.

CONTROLS: the actual operating contract (identity, tool allowlist, autonomy
tiers, cost discipline, secrets rule) lives in CLAUDE.md, in this same
directory — NOT inline here. The SDK loads it automatically as project
context via cwd + setting_sources=["project"] (confirmed live, see
https://code.claude.com/docs/en/agent-sdk/modifying-system-prompts — CLAUDE.md
injects into the conversation independently of systemPrompt, so it applies
regardless of the custom string below). Edit CLAUDE.md to change the agent's
actual rules; SYSTEM_PROMPT below is just per-invocation framing, deliberately
thin so there's exactly one place — CLAUDE.md — that's the source of truth
for what this agent is allowed to do. Keep CLAUDE.md in sync with the real
tool set / sudoers allowlist in tools.py — it deliberately does NOT mirror
~/Documents/Cowork/CUMULUS.md verbatim, since that broader design doc
describes future capabilities (local-model routing, general sudo, CIRRUS
access) this v1 skeleton does not have.
"""
import asyncio
import knowledge_freshness
import json
import time
from datetime import datetime
import pathlib
from pathlib import Path

from claude_agent_sdk import (
    ClaudeAgentOptions, ResultMessage, create_sdk_mcp_server, query, tool,
)

import budget
from alert_policy import IncidentPolicy
import heartbeat
import local_reason
import opus_approval
import tools
from ledger import ledger_append

APP_DIR = Path("/opt/cumulus-supervisor/app")
SECRETS_PATH = Path("/opt/cumulus-supervisor/state/secrets.json")
STATE_DIR = Path("/opt/cumulus-supervisor/state")
LAST_DAILY_FILE = STATE_DIR / "last-daily-check.txt"
LAST_SKIP_NOTIFY_FILE = STATE_DIR / "last-skip-notify.txt"
HEARTBEAT_INTERVAL_SEC = 60
# S67 BUG FIX: was 8, commented "after the 05:30-06:00 client jobs" -- but
# cirrus-hoaleads (Bill's HOA research, added S65) runs at 09:20, so the
# once-daily deep check reviewed a day in which the LAST client job had not run
# yet. Even a perfect reasoning pass was looking at the wrong window. Set after
# the latest client job; raise this whenever a later one is added.
DAILY_CHECK_HOUR = 10      # local time, after the 09:20 hoaleads run
SKIP_NOTIFY_MIN_GAP_SEC = 3600  # don't Telegram-spam a budget-cap skip more than hourly

SYSTEM_PROMPT = """You are the CUMULUS supervisor agent (B1, v1 skeleton).
Your operating contract — what you can do, your autonomy tiers, cost
discipline, secrets handling — is in CLAUDE.md, loaded as project context
alongside this message. Follow it. This message only gives you this run's
trigger reason; CLAUDE.md governs everything else.
"""


def _load_secrets() -> dict:
    with open(SECRETS_PATH) as f:
        return json.load(f)


def _build_mcp_tools():
    @tool("check_service_status", "Check a systemd unit's status (read-only)",
          {"unit": str})
    async def _check_service_status(args):
        return {"content": [{"type": "text", "text": tools.check_service_status(args["unit"])}]}

    @tool("check_timers", "List all systemd timers (read-only)", {})
    async def _check_timers(args):
        return {"content": [{"type": "text", "text": tools.check_timers()}]}

    @tool("tail_journal", "Tail recent journal output for a unit (read-only)",
          {"unit": str, "lines": int})
    async def _tail_journal(args):
        return {"content": [{"type": "text",
                              "text": tools.tail_journal(args["unit"], args.get("lines", 40))}]}

    @tool("check_open_client_promises",
          "Check what we have told a client we would do and not yet delivered "
          "(read-only). Reports overdue promises; you cannot deliver them "
          "yourself — client work is never your call. Report to Buddy, or use "
          "request_guidance if it is unclear what is blocking.", {})
    async def _check_open_client_promises(args):
        return {"content": [{"type": "text",
                              "text": tools.check_open_client_promises()}]}

    @tool("check_duplicate_client_answers",
          "Check whether a client was sent the same answer twice on one thread "
          "(read-only). Reports only — re-answering or correcting a client is a "
          "client send, which is never your call.", {"hours": int})
    async def _check_duplicate_client_answers(args):
        return {"content": [{"type": "text",
                              "text": tools.check_duplicate_client_answers(
                                  args.get("hours", 168))}]}

    @tool("check_thread_stalls",
          "Check for client messages with no substantive reply (an ack does not "
          "count) (read-only). Hits marked 'queued as build/research' are "
          "expected; 'REPLY EXPECTED' is the one that matters. You cannot answer "
          "a client — report it, or use request_guidance if it is unclear what "
          "is blocking.", {"hours": int})
    async def _check_thread_stalls(args):
        return {"content": [{"type": "text",
                              "text": tools.check_thread_stalls(args.get("hours", 48))}]}

    @tool("check_high_value_field_overwrites",
          "Check whether a researched field (board contact, email, management "
          "company) on a warm-or-better client lead was overwritten with a "
          "different value (read-only). ESCALATE, NEVER REVERT — which value is "
          "correct is a judgment call about client data.", {"hours": int})
    async def _check_high_value_field_overwrites(args):
        return {"content": [{"type": "text",
                              "text": tools.check_high_value_field_overwrites(
                                  args.get("hours", 168))}]}

    @tool("check_intake_health",
          "Check whether client intake is actually WORKING on both boxes, not "
          "merely running (read-only). Intake is a KeepAlive loop, so service "
          "status reports healthy even when every iteration is failing — this "
          "reads when it last COMPLETED a poll. A stale intake means client "
          "mail is arriving and being silently ignored.", {"stale_minutes": int})
    async def _check_intake_health(args):
        return {"content": [{"type": "text",
                              "text": tools.check_intake_health(
                                  args.get("stale_minutes", 40))}]}

    @tool("check_credentials_health",
          "Verify CUMULUS credentials.json currently parses (read-only, never returns values)", {})
    async def _check_credentials_health(args):
        return {"content": [{"type": "text", "text": tools.check_credentials_health()}]}

    @tool("check_cirrus_timemachine",
          "Check CIRRUS's Time Machine backup health over its admin API (read-only, "
          "scoped token — cannot reach anything else on CIRRUS)", {})
    async def _check_cirrus_timemachine(args):
        return {"content": [{"type": "text", "text": tools.check_cirrus_timemachine()}]}

    @tool("restart_service",
          "Restart an allow-listed systemd unit (reversible, TIER_AUTO)", {"unit": str})
    async def _restart_service(args):
        return {"content": [{"type": "text", "text": tools.restart_service(args["unit"])}]}

    @tool("reset_failed",
          "Clear an allow-listed systemd unit's failed state (reversible, TIER_AUTO)", {"unit": str})
    async def _reset_failed(args):
        return {"content": [{"type": "text", "text": tools.reset_failed(args["unit"])}]}

    # S685 (Buddy, 11-25): only what cannot be resolved reaches him. The pass
    # summary is recorded for Telewarden; alert_buddy is gated in tools.py.
    @tool("record_summary",
          "End every pass with exactly one call: your summary (headline line, one line per "
          "finding starting with the unit or job name, one OK: line). Recorded for Telewarden "
          "on CIRRUS, which cases each finding and lists it in Buddy's morning brief. It is NOT "
          "sent to Buddy unless Telewarden has stopped reading.",
          {"message": str})
    async def _record_summary(args):
        return {"content": [{"type": "text", "text": tools.record_summary(args["message"])}]}

    @tool("alert_buddy",
          "Telegram Buddy now about a NEW incident that affects a client (Bill, Alyssa, Aggie, "
          "Justin, Rob or RCW) today, that you could not fix and could not file as a repair ticket. "
          "incident = the unit or job name. A repeat within 7 days, a ticketed incident, a "
          "non-client case or more than 2 a day is held for Telewarden instead. Decisions that "
          "are his go through request_guidance. Still end with record_summary.",
          {"message": str, "incident": str, "client": str})
    async def _alert_buddy(args):
        return {"content": [{"type": "text", "text": tools.alert_buddy(
            args["message"], args.get("incident", ""), args.get("client", ""))}]}

    @tool("file_repair_ticket",
          "File a repair ticket so the dev-loop can write an actual CODE FIX for a unit that a "
          "restart cannot repair. Call this after you have confirmed a failed unit, tried "
          "restart_service, and it failed again — that means the fault is in the code, not in a "
          "dead process. Pass the diagnosis you already gathered (what the unit does, the failing "
          "line from tail_journal, what you tried); that text is what gets built against. Nothing "
          "ships from this: at most it becomes a patch awaiting Buddy's one tap. Say in your "
          "record_summary that you filed it.",
          {"unit": str, "diagnosis": str})
    async def _file_repair_ticket(args):
        return {"content": [{"type": "text",
                              "text": tools.file_repair_ticket(args["unit"],
                                                               args["diagnosis"])}]}

    @tool("request_opus_upgrade",
          "Ask Buddy's permission (via Telegram) to use Opus starting next pass, for a task that "
          "genuinely seems to need deeper reasoning than Sonnet can give it", {"reason": str})
    async def _request_opus_upgrade(args):
        return {"content": [{"type": "text", "text": tools.request_opus_upgrade(args["reason"])}]}

    @tool("request_guidance",
          "Ask Buddy for actual direction (via Telegram) when genuinely stuck: you've tried your "
          "allowed diagnostics/fixes, the problem persists, and no remaining tool can address it. "
          "NOT for routine anomalies you can already report via record_summary. His free-text reply "
          "is handed to you at the start of your next run.", {"issue": str, "question": str})
    async def _request_guidance(args):
        return {"content": [{"type": "text",
                              "text": tools.request_guidance(args["issue"], args["question"])}]}

    return [_check_service_status, _check_timers, _tail_journal,
            _check_open_client_promises, _check_duplicate_client_answers,
            _check_thread_stalls, _check_high_value_field_overwrites,
            _check_intake_health,
            _check_credentials_health, _check_cirrus_timemachine,
            _restart_service, _reset_failed, _file_repair_ticket, _record_summary, _alert_buddy,
            _request_opus_upgrade, _request_guidance]


async def run_reasoning_pass(reason: str) -> float:
    """Runs one claude-agent-sdk reasoning pass. Returns cost in USD.

    S64: model is explicitly pinned (was previously unset -- silently riding
    the SDK's default rather than a deliberate choice). Defaults to Sonnet;
    upgrades to Opus for exactly ONE pass if opus_approval.consume_approval()
    finds Buddy approved a pending request via Telegram reply -- consuming it
    means the pass after this one reverts to Sonnet automatically, so an
    upgrade never silently persists."""
    secrets = _load_secrets()
    mcp_tools = _build_mcp_tools()
    server = create_sdk_mcp_server(name="supervisor", tools=mcp_tools)
    allowed = [f"mcp__supervisor__{t.name}" for t in mcp_tools]

    upgraded = opus_approval.consume_opus_approval()
    guidance = opus_approval.consume_guidance()
    model = "opus" if upgraded else "sonnet"

    options = ClaudeAgentOptions(
        tools=[],  # Only the explicit MCP tools; no inherited shell/file tools.
        strict_mcp_config=True,
        mcp_servers={"supervisor": server},
        allowed_tools=allowed,
        permission_mode="bypassPermissions",
        system_prompt=knowledge_freshness.apply(SYSTEM_PROMPT, model),
        model=model,
        max_turns=12,
        max_budget_usd=3.00 if upgraded else 1.00,
        env={"ANTHROPIC_API_KEY": secrets["anthropic_api_key"]},
        cwd=str(APP_DIR),
        setting_sources=["project"],  # loads CLAUDE.md from cwd (APP_DIR) as project context
    )

    prompt = f"Reasoning pass triggered because: {reason}. Do your check now."
    if upgraded:
        prompt += (" NOTE: Buddy approved an Opus upgrade for this pass "
                   "(your prior request). This is a one-time upgrade -- "
                   "you're back on Sonnet next time.")
    if guidance:
        prompt += (f" NOTE: Buddy replied to your prior request_guidance escalation "
                   f"with: \"{guidance}\" -- act on this before anything else this run.")
    cost = None
    failed = False
    async for msg in query(prompt=prompt, options=options):
        if isinstance(msg, ResultMessage):
            cost = msg.total_cost_usd
            failed = bool(getattr(msg, 'is_error', False))
    if failed or cost is None:
        error = RuntimeError('supervisor reasoning pass did not complete successfully')
        error.cost = cost
        raise error
    return cost


def _daily_check_due() -> bool:
    today = datetime.now().strftime("%Y-%m-%d")
    if datetime.now().hour < DAILY_CHECK_HOUR:
        return False
    return not (LAST_DAILY_FILE.exists() and LAST_DAILY_FILE.read_text().strip() == today)


def _mark_daily_done():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LAST_DAILY_FILE.write_text(datetime.now().strftime("%Y-%m-%d"))


def _should_notify_skip() -> bool:
    if not LAST_SKIP_NOTIFY_FILE.exists():
        return True
    try:
        last = float(LAST_SKIP_NOTIFY_FILE.read_text().strip())
    except ValueError:
        return True
    return (time.time() - last) >= SKIP_NOTIFY_MIN_GAP_SEC


def _mark_skip_notified():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LAST_SKIP_NOTIFY_FILE.write_text(str(time.time()))


def _handle_trigger(reason: str, is_daily: bool):
    success = False
    try:
        allowed, spent, why = budget.allow(est_cost_usd=1.00)
        if allowed:
            cost = asyncio.run(run_reasoning_pass(reason))
            budget.record(cost, detail=reason)
            ledger_append({"event": "reasoning-pass", "tool": "supervisor_agent",
                           "tier_name": "n/a", "detail": reason,
                           "result": f"cost=${cost:.4f}"})
            success = True
        else:
            ledger_append({"event": "reasoning-pass-skipped", "tool": "supervisor_agent",
                           "tier_name": "n/a", "detail": reason, "result": why})
            # S292 (T113): send_telegram never raises -- it RETURNS "FAILED: ...".
            # Only a notice that went out starts the hour's quiet period.
            # S685: a spend cap is Buddy's decision, so this still goes to him.
            if _should_notify_skip() and tools.send_telegram(
                    f"CUMULUS supervisor: {reason}. Skipping AI review — this month's "
                    f"${budget.MONTHLY_CAP_USD:.2f} cap reached (${spent:.2f} spent).",
                    kind="budget") == "sent":
                _mark_skip_notified()
    except Exception as exc:
        if getattr(exc, 'cost', None) is not None:
            budget.record(exc.cost, detail=reason + ' (failed SDK pass)')
        ledger_append({"event": "reasoning-pass-failed", "tool": "supervisor_agent",
                       "detail": reason, "result": type(exc).__name__})
    if is_daily:
        _mark_daily_done()
    return success


def main_loop():
    print("CUMULUS supervisor starting", flush=True)
    policy = IncidentPolicy(STATE_DIR / 'heartbeat-incidents.json')
    while True:
        hb = heartbeat.run_heartbeat()
        try:
            opus_approval.retry_failed_deliveries(
                lambda text: tools.send_telegram(text, kind="guidance", via="retry"))
            opus_approval.check_for_reply()
            hb['reply_id'] = opus_approval.ready_reply_id()
        except (OSError, ValueError, TypeError, KeyError):
            hb['scan_degraded'] = True
            hb['detail'] += '; decision state unreadable; preserved for recovery'
        due = policy.observe(hb, time.time())
        daily = _daily_check_due()
        if due or daily:
            tools.ALERT_CONTEXT = policy.context()
            tools.INCIDENT_ACTIONS = []
            reason = ("heartbeat new/retry incidents: " + ', '.join(due) +
                      "; " + hb['detail']) if due else "scheduled daily check"
            # One pass can satisfy today's daily review as well as a new incident.
            reason += '\nUnresolved incident state: ' + json.dumps(policy.summary(time.time()))
            success = _handle_trigger(reason, is_daily=daily)
            # S375 Phase 1 (Buddy): deterministic shadow second opinion. The
            # production pass above is unchanged; this only RECORDS a free
            # local-model verdict beside it for agreement measurement. Marker-
            # gated (state/shadow-reason.enabled); must never affect the run.
            try:
                shadow = local_reason.maybe_shadow(
                    "incident review" if due else "daily check",
                    reason, json.dumps({'heartbeat': hb, 'policy': policy.summary(time.time())}),
                    key=','.join(due)[:64])
                ledger_append({"event": "shadow-reason", "tool": "local_reason",
                               "tier_name": "auto", "detail": ("due=" + ','.join(due)) if due else "daily",
                               "result": (f"ok={shadow.get('ok')} ep={shadow.get('endpoint')}"
                                          if shadow.get("ran") else "off")})
            except Exception:
                pass  # shadow must never break the heartbeat loop
            policy.complete(success, time.time(), tools.INCIDENT_ACTIONS)
        # Independent shadow receipt only, after existing alert handling.
        # Reuse the heartbeat's cached restricted feed; no new remote authority.
        observe_investigation()
        time.sleep(HEARTBEAT_INTERVAL_SEC)


def observe_investigation():
    try:
        from investigation import safe_observe, investigate
        def observe():
            feed = heartbeat.completeness.supervisor_feed() or {}
            return investigate(feed.get('jobs'), 'CUMULUS',
                               STATE_DIR / 'shadow-investigation.sqlite',
                               cadence=feed.get('cadence_h'))
        return safe_observe(observe)
    except Exception:
        print('Skywarden shadow investigator unavailable; alerts unchanged', flush=True)
        return None


# ── selftest ──────────────────────────────────────────────────────────────────
def selftest() -> bool:
    import unittest
    import test_alert_policy
    import test_investigation
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromModule(module)
                           for module in (test_alert_policy, test_investigation)))
    return result.wasSuccessful()


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        raise SystemExit(0 if selftest() else 1)
    main_loop()
