#!/usr/bin/env python3
"""
spend_watch.py  (S809, 2026-12-22)
===============================================================================
Buddy, 12-22: "Set up warnings" -- 14 days of cloud spending notices on CIRRUS
and CUMULUS. It only reads: it never blocks, delays or reroutes a call, and no
model code imports it. Plan: Cowork docs/proposals/SPENDING-CAPS-PROPOSAL-2026-12-22.md.

Every hour each box adds up its own cloud calls for the current UTC day (and the
one before, for calls made after the last check of the day) from
out/llm-spend-ledger.jsonl, plus Skywarden's own ledger on cumulus1. When a task,
or the whole server, passes its level in config/spend_watch.json, Buddy gets one
Telegram; he gets another only when it reaches twice the amount he was last told.
Paid calls recorded at $0 are named too, since no level can catch them. A task tag
or session ID never goes to Telegram: a job without an entry in "names" is called
"A job without a label", and --report on the box shows which one it is.

Amounts are the ledger's estimates at configured rates, not provider invoices.
Brave search fees and MacBook work are not in these ledgers.

Notices cover "first_day" to "last_day" and then stop by themselves; --report
counts the full days from "measured_from". A failed run records job_status
"spendwatch" / "spendwatchcumulus" not ok.

  python3 spend_watch.py              # the hourly check
  python3 spend_watch.py --dry-run    # print what it would send; change nothing
  python3 spend_watch.py --report     # per task: total, highest day, days over
  python3 spend_watch.py --selftest
"""
import json
import math
import os
import socket
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
CONFIG = HERE / "config" / "spend_watch.json"
LEDGER = HERE / "out" / "llm-spend-ledger.jsonl"
STATE = HERE / "logs" / "spend-watch-state.json"
LOCAL = {"ollama", "vllm"}
TOTAL = "server-total"
PER_MESSAGE = 20                         # immaculate_agent.send_telegram cuts at 4,000 characters


def load_config(host, path=None):
    cfg = json.loads(Path(path or CONFIG).read_text())
    if cfg.get("version") != 1:
        raise ValueError("unknown spend_watch.json version")
    for key in ("first_day", "measured_from", "last_day"):
        datetime.strptime(cfg[key], "%Y-%m-%d")
    box = cfg["hosts"][host]
    for v in [box["server_total"], box["unlisted"], *box["task_daily_usd"].values()]:
        if type(v) not in (int, float) or not math.isfinite(v) or v <= 0:
            raise ValueError("a level must be a number above zero")
    return cfg, box


def read_ledger(path, wanted):
    """Cloud rows as (UTC day, task, dollars), for days where wanted(day) is true."""
    out = []
    with open(path) as f:
        for line in f:
            if not line.endswith("\n"):
                break                    # a job is writing this row; the next run has it
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("provider") in LOCAL or not wanted(str(r["ts"])[:10]):
                continue
            task = r.get("task") or r.get("session_id") or "untagged"
            if str(r.get("session_id")).startswith("renewal-"):
                task = "renewal-tests"
            out.append((r["ts"][:10], task, float(r["cost"])))
    return out


def read_skywarden(path, wanted):
    """Same rows from Skywarden's root-only ledger, whose times are box-local."""
    r = subprocess.run(["sudo", "-n", "cat", path], capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise RuntimeError("Skywarden ledger not readable")
    return parse_skywarden(r.stdout, wanted)


def parse_skywarden(text, wanted):
    out = []
    for line in text.splitlines():
        if line.strip():
            r = json.loads(line)
            day = datetime.fromisoformat(r["ts"]).astimezone(timezone.utc).strftime("%Y-%m-%d")
            if wanted(day):
                out.append((day, "skywarden", float(r["cost_usd"])))
    return out


def totals(rows):
    """{day: {task: [dollars, calls recorded at $0]}}, with the server total."""
    days = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    for day, task, usd in rows:
        days[day][task][0] += usd
        days[day][task][1] += usd == 0
        days[day][TOTAL][0] += usd
    return days


def level(box, task):
    return box["server_total"] if task == TOTAL else box["task_daily_usd"].get(task, box["unlisted"])


def label_for(task, names):
    """What Buddy is told. Never the raw tag: it can carry a private identifier."""
    if task == TOTAL:
        return "All cloud calls on this server"
    return names.get(task) or names.get(task.split(":")[0]) or "A job without a label"


def notices(day, tasks, box, names, told):
    """[(day, state key, amount, line)] still to tell Buddy about one day. PURE.
    told holds the amount he was last given for each key."""
    out = []
    for task, (usd, zero) in sorted(tasks.items(), key=lambda kv: (kv[0] != TOTAL, -kv[1][0])):
        name, lim, key = label_for(task, names), level(box, task), f"{day}|{task}"
        if usd >= max(lim, 2 * told.get(key, 0)):
            out.append((day, key, usd, f"{name}: ${usd:.2f} (level ${lim:.2f})"))
        if zero and f"{key}|zero" not in told:
            out.append((day, f"{key}|zero", zero,
                        f"{name}: {zero} paid call(s) recorded at $0.00; the price needs checking"))
    return out


def message(label, found, today):
    """One Telegram. Worded as a notice: a spending level is not a fault for
    Telewarden to repair, so it must not read like one."""
    lines = [f"\U0001F4B5 Cloud spending, {label}"]
    for day in sorted({n[0] for n in found}, reverse=True):
        when = "Today" if day == today else datetime.strptime(day, "%Y-%m-%d").strftime("%b %-d")
        lines += [f"{when}:"] + [f"• {n[3]}" for n in found if n[0] == day]
    return "\n".join(lines + ["Nothing was blocked. Each day runs 7 PM to 7 PM Eastern (UTC)."])


def _load_state(path):
    return json.loads(path.read_text()) if path.exists() else {}


def _save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)


def check(host, now=None, dry=False, send=None, config=None, ledger=None, state_path=None, sky=None):
    """-> (ok, note). A level counts as told only after Telegram accepted it."""
    now = now or datetime.now(timezone.utc)
    cfg, box = load_config(host, config)
    today = now.strftime("%Y-%m-%d")
    if (now - timedelta(days=1)).strftime("%Y-%m-%d") > cfg["last_day"]:
        return True, f"trial ended {cfg['last_day']}; no notices"
    days = {d for d in (today, (now - timedelta(days=1)).strftime("%Y-%m-%d"))
            if cfg["first_day"] <= d <= cfg["last_day"]}
    rows, problem = read_ledger(ledger or LEDGER, days.__contains__), ""
    if box.get("skywarden_ledger"):
        try:                             # its trouble must not hide the main ledger
            rows += (sky or read_skywarden)(box["skywarden_ledger"], days.__contains__)
        except Exception as e:
            problem = f"Skywarden ledger not counted ({type(e).__name__})"
    by_day = totals(rows)
    state_path = Path(state_path or STATE)
    state = _load_state(state_path)
    found = [n for d in sorted(days, reverse=True)
             for n in notices(d, by_day.get(d, {}), box, cfg["names"], state)]
    note = f"${by_day[today][TOTAL][0] if today in by_day else 0:.2f} today (UTC)"
    for i in range(0, len(found), PER_MESSAGE):
        batch = found[i:i + PER_MESSAGE]
        text = message(box["label"], batch, today)
        if dry:
            print(text)
            continue
        result = send(text)
        if result != "sent":
            return False, f"{note}; {len(found) - i} notice(s) not delivered: {result}"
        state.update({key: amount for _, key, amount, _ in batch})
        _save_state(state_path, state)
    if found:
        note += "; dry run, nothing sent" if dry else f"; sent {len(found)} notice(s)"
    return not problem, note + (f"; {problem}" if problem else "")


def report(host):
    cfg, box = load_config(host)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    first, last = cfg["measured_from"], min(cfg["last_day"], today)
    if last < first:                     # before the trial's first full day: show the last 14
        first = (datetime.now(timezone.utc) - timedelta(days=13)).strftime("%Y-%m-%d")
    wanted = lambda d: first <= d <= last  # noqa: E731
    rows = read_ledger(LEDGER, wanted)
    if box.get("skywarden_ledger"):
        rows += read_skywarden(box["skywarden_ledger"], wanted)
    by_day = totals(rows)
    print(f"{box['label']}: UTC days {first} to {last}")
    print(f"{'task':42} {'total':>8} {'highest':>8} {'on':>6} {'level':>6} {'days over':>9} {'$0 calls':>8}")
    tasks = {t for d in by_day.values() for t in d}
    for task in sorted(tasks, key=lambda t: -sum(d[t][0] for d in by_day.values() if t in d)):
        per = {d: v[task] for d, v in by_day.items() if task in v}
        top = max(per, key=lambda d: per[d][0])
        lim = level(box, task)
        print(f"{task[:42]:42} {sum(v[0] for v in per.values()):8.2f} {per[top][0]:8.2f} {top[5:]:>6} "
              f"{lim:6.2f} {sum(v[0] >= lim for v in per.values()):9d} {sum(v[1] for v in per.values()):8d}")


def selftest():
    import unittest
    suite = unittest.defaultTestLoader.loadTestsFromName("test_spend_watch")
    return unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful()


def main(argv):
    args = argv[1:]
    if args == ["--selftest"]:
        return 0 if selftest() else 1
    host = socket.gethostname().split(".")[0].lower()
    if args == ["--report"]:
        report(host)
        return 0
    if args == ["--dry-run"]:
        ok, note = check(host, dry=True)
        print(note)
        return 0 if ok else 1
    if args:
        print("usage: spend_watch.py [--dry-run | --report | --selftest]", file=sys.stderr)
        return 2
    import job_status
    try:
        from immaculate_agent import send_telegram
        ok, note = check(host, send=send_telegram)
    except Exception as e:               # named kind only: a ledger row must not reach a log
        ok, note = False, f"failed: {type(e).__name__}"
    job_status.record("spendwatchcumulus" if host == "cumulus1" else "spendwatch", ok, note)
    print(f"{datetime.now():%Y-%m-%d %H:%M} {note}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
