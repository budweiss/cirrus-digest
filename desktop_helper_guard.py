"""CIRRUS-only guard for two redundant desktop helpers; never repairs servers.

Called by the existing five-minute Tailscale maintenance job. No network calls,
firewall edits, model loading or notifications. All mutations use cowork-change.
"""
import json
import os
import platform
import re
import subprocess
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABELS = {
    "com.ollama.ollama": "system/com.ollama.serve",
    "io.tailscale.ipn.macos.login-item-helper": "system/homebrew.mxcl.tailscale",
}
APP = "/Applications/Ollama.app/Contents/MacOS/Ollama"


def command(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=15)


def disabled_labels(text):
    return set(re.findall(r'"([^"]+)"\s*=>\s*(?:disabled|true)\b', text))


def server_running(text):
    return bool(re.search(r"^\s*state = running$", text, re.M)
                and re.search(r"^\s*pid = [1-9][0-9]*$", text, re.M))


def app_pids(text):
    found = []
    for line in text.splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2 and fields[0].isdigit() and fields[1] == APP:
            found.append(int(fields[0]))
    return found


def guard(logs=None, repair=False, run=command, now=None, darwin=None,
          uid=None, exists=None):
    logs = Path(logs or HERE / "logs")
    now = time.time() if now is None else now
    darwin = platform.system() == "Darwin" if darwin is None else darwin
    uid = os.getuid() if uid is None else uid
    exists = (lambda p: Path(p).exists()) if exists is None else exists
    if not darwin or uid != 501:
        return {"status": "not_applicable"}
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "desktop-helper-guard.json"
    try:
        previous = json.loads(path.read_text()) if path.exists() else {}
        attempts = previous.get("attempts", {})
        if not isinstance(attempts, dict):
            raise ValueError("invalid attempt ledger")
    except (ValueError, OSError):
        # Do not overwrite or reset a damaged repair budget.
        return {"status": "invalid_state_no_repair"}
    result = {"at": now, "repair_enabled": repair, "helpers": {}, "attempts": attempts}
    if exists(logs / "desktop-helper-guard.hold"):
        result["status"] = "held"
    else:
        try:
            off = run(["launchctl", "print-disabled", "gui/501"])
            if off.returncode:
                raise RuntimeError("gui domain unavailable")
            disabled = disabled_labels(off.stdout)
            processes = run(["ps", "-axo", "pid=,comm="])
            if processes.returncode:
                raise RuntimeError("process probe failed")
            for label, server in LABELS.items():
                target = "gui/501/" + label
                loaded = run(["launchctl", "print", target]).returncode == 0
                pids = app_pids(processes.stdout) if label == "com.ollama.ollama" else []
                row = {"disabled": label in disabled, "loaded": loaded,
                       "desktop_process_count": len(pids)}
                result["helpers"][label] = row
                if row["disabled"] and not loaded and not pids:
                    row["status"] = "ok"
                    continue
                daemon = run(["launchctl", "print", server])
                if daemon.returncode or not server_running(daemon.stdout):
                    row["status"] = "server_unhealthy_no_repair"
                    continue
                server_pid = re.search(r"^\s*pid = ([1-9][0-9]*)$", daemon.stdout, re.M)
                if server_pid and int(server_pid.group(1)) in pids:
                    row["status"] = "server_identity_conflict_no_repair"
                    continue
                if label.startswith("io.tailscale") and exists("/Applications/Tailscale.app"):
                    row["status"] = "desktop_install_changed_no_repair"
                    continue
                history = attempts.get(label, [])
                if not isinstance(history, list) or any(not isinstance(t, (int, float)) for t in history):
                    row["status"] = "invalid_budget_no_repair"
                    continue
                if len([t for t in history if now - t < 86400]) >= 3:
                    row["status"] = "repair_limit_no_repair"
                    continue
                if not repair:
                    row["status"] = "drift_report_only"
                    continue
                # Persist admission before any mutation; preserve all earlier attempts.
                attempts.setdefault(label, []).append(now)
                path.write_text(json.dumps(result, indent=2) + "\n")
                def change(args):
                    r = run(["sudo", "-n", "/usr/local/bin/cowork-change", "--by", "codex",
                             "--why", "Desktop helper guard: suppress redundant GUI prompt; preserve system server",
                             "--", *args])
                    if r.returncode:
                        raise RuntimeError("logged repair failed")
                try:
                    if label not in disabled:
                        change(["launchctl", "disable", target])
                    if loaded:
                        change(["launchctl", "bootout", target])
                    for pid in pids:
                        # Recheck identity immediately before signalling; no broad pkill.
                        current = run(["ps", "-p", str(pid), "-o", "comm="])
                        if current.returncode == 0 and current.stdout.strip() == APP:
                            change(["/bin/kill", "-TERM", str(pid)])
                    after = run(["launchctl", "print-disabled", "gui/501"])
                    unloaded = run(["launchctl", "print", target]).returncode != 0
                    proc = run(["ps", "-axo", "pid=,comm="])
                    alive = app_pids(proc.stdout) if label == "com.ollama.ollama" else []
                    daemon_after = run(["launchctl", "print", server])
                    verified = (after.returncode == 0 and label in disabled_labels(after.stdout)
                                and unloaded and proc.returncode == 0 and not alive
                                and daemon_after.returncode == 0 and server_running(daemon_after.stdout))
                    row["status"] = "repaired" if verified else "verification_failed"
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    row["status"] = "repair_failed"
            statuses = [r["status"] for r in result["helpers"].values()]
            result["status"] = ("needs_attention" if any(s not in ("ok", "repaired") for s in statuses)
                                else "repaired" if "repaired" in statuses else "ok")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            result["status"] = "probe_failed_no_repair"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(result, indent=2) + "\n")
    temp.replace(path)
    return result
