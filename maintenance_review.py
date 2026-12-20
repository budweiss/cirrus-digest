"""Local display only. Never write to renewal evidence, approvals or reviewer inputs."""
import copy
import json
import os
from pathlib import Path
import re
import tempfile


def audit_details(packet, details, before=None):
    """Display only. Never feed prior votes into an approval decision."""
    rows = copy.deepcopy(details)
    for row in rows:
        if row.get("status") != "evidence_review_pending":
            continue
        row["reviews"], row["verdicts"], row["issues"], row["rechecks"] = [], [], [], []
        row["review_source"] = "no matching review"
        if not row.get("record_sha256") or not row.get("case_sha256"):
            continue
        for path in reversed(sorted(packet.glob("auto-review-*.json"))):
            if before and path.name >= before:
                continue
            try:
                audit = json.loads(path.read_text())
            except (OSError, ValueError):
                break
            if audit.get("evidence_only"):
                continue
            matches = [d for d in audit["details"] if d["record"] == row["record"]]
            if len(matches) != 1:
                break
            orig = matches[0]
            if orig.get("reviews") and all(v.get("reason") in (
                    "reviewer control unavailable or failed", "operator evidence rerun")
                    for v in orig["reviews"]):
                continue
            if (orig.get("record_sha256") != row["record_sha256"]
                    or orig.get("case_sha256") != row["case_sha256"]
                    or orig.get("status") != row["status"] or not orig.get("reviews")
                    or any(v.get("reason") in ("reviewer control unavailable or failed", "operator evidence rerun")
                           for v in orig["reviews"])):
                break
            for name in ("reviews", "verdicts", "issues", "rechecks", "format_cleared"):
                if name in orig:
                    row[name] = orig[name]
            row["review_source"] = path.name
            break
    return rows


def maintenance_lines(logs):
    """Counts and versions only. Never forward reviewer text or raw ledger notes."""
    logs = Path(logs)
    lines = []
    job = json.loads((logs / "jobs-status.json").read_text()).get("foundationrenewalauto", {})
    match = re.fullmatch(r"reviewed=(\d+) renewed=(\d+) held=(\d+) evidence_pending=(\d+) packets=\d+(?: changed_since_packet=(\d+))?", job.get("note", ""))
    if match:
        reviewed, renewed, held, pending, changed = match.groups()
        lines.append(f"• Last renewal run checked {reviewed}, renewed {renewed}, held {held}. "
                     f"Pending strict reviews {pending}, changed records {changed or '0'}. Daily review at 10 AM ET.")
    path = logs / "cloudflared-update.json"
    if path.exists():
        data = json.loads(path.read_text())
        status = data.get("result")
        version = data.get("running") or ""
        if status in ("current", "upgraded") and data.get("channel") == "signed" and re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
            lines.append(f"• Cirrus tunnel {version} ({status}). Automatic signed updates enabled.")
        elif status in ("rolled-back", "probe-failed", "skipped", "held", "ROLLBACK-FAILED", "error", "unreadable", "deferred", "refused-downgrade"):
            lines.append(f"• Cirrus tunnel update needs review ({status}). Check the connector before retrying.")
    return lines


def save_followup_view(packet, audit):
    """Keep the rerun untouched. Display matching original findings separately."""
    data = json.loads(audit.read_text())
    rows = audit_details(packet, data["details"], before=audit.name)
    view = {"evidence_only": True, "source": audit.name, "details": rows}
    with tempfile.NamedTemporaryFile(mode="w", dir=packet, delete=False) as f:
        json.dump(view, f, indent=2)
    os.replace(f.name, packet / "followup-review.json")
