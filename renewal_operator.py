#!/usr/bin/env python3
"""renewal_operator.py (S750, renewal plan step 6): the same-day operator evidence review.

The 10:00 automatic review leaves some records "evidence_review_pending". An operator
(a Claude session) reads every case of such a record in full and writes a clear or
confirmed_defect assessment with quoted evidence. foundation_renewal_auto.evidence_check
accepts it, and a rerun of the review renews the cleared records and holds the defects.
This replaces the per-session S724, S735 and S737 scripts. Run on CIRRUS.

  python3 renewal_operator.py list
  python3 renewal_operator.py show HOST ROUTE FIELD INDEX [CASE FIELD [START LEN]]
  python3 renewal_operator.py grep HOST ROUTE FIELD INDEX CASE FIELD REGEX
  python3 renewal_operator.py check --by NAME FILE     reads only
  python3 renewal_operator.py apply --by NAME FILE     writes the evidence, reruns the review

FILE is a JSON list of {"host", "record": [route, field, index], "assessment":
"clear"|"confirmed_defect", "rationale", "all_requirements_checked": true, "checks":
[{"SYSTEM_INSTRUCTIONS", "INPUT", "NEW", "explanation"}, one per case]}; each quote
must appear in that case's evidence.

Guards: protected routes, and any record whose evidence carries private workflow input,
are refused, so medical, client and private content never reaches the operator's session; only records the newest audit of a packet under 20 h
old left pending; every row must pass evidence_check before anything is written; an
operator row already in the packet is never replaced; the rerun holds the review lock.
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import foundation_renewal_auto as fra

PROTECTED = ("foundation:alopecia-", "foundation:billsnow", "foundation:hoa-leads", "hoa_screening",
             "foundation:intake", "foundation:privacy")
FRESH_H = 20     # run_once skips an older packet; its evidence is not fresh
FIELDS = ("SYSTEM_INSTRUCTIONS", "INPUT", "NEW", "PRIOR")


def protected(route):
    return route.startswith(PROTECTED)


def private_evidence(packet, key):
    """True when a fixture of this record carries private workflow input, which only
    owned reviewers may read (business_idea_ideate._private_requirement_gate). Unreadable
    evidence counts as private."""
    try:
        item = [i for i in json.loads((packet / "decisions.json").read_text())["records"]
                if (i["route"], i["field"], i["index"]) == tuple(key)][0]
        rows = json.loads((packet / item["evidence_file"]).read_text())
        return any("private_workflow_input" in r or "private_workflow_version" in r for r in rows
                   if (r.get("route"), r.get("field"), r.get("index")) == tuple(key))
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return True


def off_limits(packet, key):
    """Protected route, or private workflow input: never read in the operator's session."""
    return protected(key[0]) or private_evidence(packet, key)


def packet_for(host, root=None):
    """The newest packet of that host, or None when there is none under FRESH_H hours."""
    root = fra.EVROOT if root is None else Path(root)
    found = sorted(p for p in root.glob("renewal-*-" + host) if fra.PACKET_RE.fullmatch(p.name))
    if not found or fra.packet_age_hours(found[-1]) > FRESH_H:
        return None
    return found[-1]


def pending(packet):
    """Records the newest automatic review of this packet left evidence_review_pending."""
    audits = sorted(packet.glob("auto-review-*.json"))
    if not audits:
        return []
    details = json.loads(audits[-1].read_text()).get("details", [])
    return [tuple(d["record"]) for d in details if d.get("status") == "evidence_review_pending"]


def review_running(root=None):
    """True while the automatic review holds its lock (the 10:00 run is not finished)."""
    path = (fra.EVROOT if root is None else Path(root)) / "foundation-renewal-auto.lock"
    if not path.exists():
        return False
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(lock, fcntl.LOCK_UN)
    return False


def registry(host):
    if host == "cumulus":
        return json.loads(fra.command(["ssh", "-o", "BatchMode=yes", "cumulus1", "cat",
                                       "/home/buddy/cirrus-digest/config/model_capabilities.json"],
                                      "read CUMULUS registry"))
    return json.loads(fra.renewal.REGISTRY.read_text())


def cases_for(packet, key):
    item = [i for i in json.loads((packet / "decisions.json").read_text())["records"]
            if (i["route"], i["field"], i["index"]) == key][0]
    matched = [v for h, v in fra.packet_sections(packet).items() if h.startswith("# %s  %s[%d]  " % key)]
    return fra.complete_cases(packet, item, matched[0])


def evidence(case):
    return json.loads(case.split("REVIEW EVIDENCE (JSON): ", 1)[1])


def build(spec, by, packets, registries):
    """-> {host: [rows]} for evidence_check, or raises ValueError naming the first problem."""
    if not isinstance(spec, list) or not spec:
        raise ValueError("FILE must be a non-empty JSON list")
    if not by or by.lower() in ("qwen", "gpt-oss", fra.MODEL.lower()):
        raise ValueError("--by must name the operator, not a reviewer model")
    out, seen = {}, set()
    for n, s in enumerate(spec):
        host, key = s.get("host"), tuple(s.get("record") or ())
        where = "row %d %s" % (n, "/".join(map(str, key)))
        if host not in packets or len(key) != 3:
            raise ValueError(where + ": host must be cumulus or cirrus, record [route, field, index]")
        if protected(key[0]):
            raise ValueError(where + ": protected route; it stays out of the operator review")
        if packets[host] is None:
            raise ValueError(where + ": no %s packet under %d h old" % (host, FRESH_H))
        if private_evidence(packets[host], key):
            raise ValueError(where + ": private workflow input (protected); it stays out of the operator review")
        if key not in pending(packets[host]):
            raise ValueError(where + ": not left pending by the newest review of " + packets[host].name)
        if (host, key) in seen:
            raise ValueError(where + ": listed twice")
        seen.add((host, key))
        if (s.get("assessment") not in ("clear", "confirmed_defect") or s.get("all_requirements_checked") is not True
                or not isinstance(s.get("rationale"), str) or not s["rationale"].strip()):
            raise ValueError(where + ": needs assessment, a rationale and all_requirements_checked true")
        cases = cases_for(packets[host], key)
        record = registries[host]["projects"][key[0]][key[1]][key[2]]
        out.setdefault(host, []).append({
            "record": list(key), "authority": "operator-evidence-review", "reviewer": by,
            "record_sha256": fra.record_sha(record), "case_sha256": fra.case_hashes(cases),
            "assessment": s["assessment"], "all_requirements_checked": True,
            "rationale": s["rationale"], "checks": s.get("checks") or []})
    return out


def merged(packet, rows):
    """The packet's operator rows plus the new ones; an existing row is never replaced."""
    path = packet / "independent-evidence.json"
    old = json.loads(path.read_text()) if path.exists() else []
    taken = {tuple(r.get("record") or ()) for r in old}
    for r in rows:
        if tuple(r["record"]) in taken:
            raise ValueError("%s already has an operator row in %s" % ("/".join(map(str, r["record"])), packet.name))
    return old + rows


def verify(packet, rows, reg):
    """Every new row must give its own assessment under evidence_check, before any write."""
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "independent-evidence.json").write_text(json.dumps(merged(packet, rows)))
        for r in rows:
            key = tuple(r["record"])
            got = fra.evidence_check(Path(td), key, reg["projects"][key[0]][key[1]][key[2]], cases_for(packet, key))
            if got != r["assessment"]:
                raise ValueError("%s: evidence_check gives %s, not %s (a quote is missing from its case, "
                                 "or a check per case is missing)" % ("/".join(map(str, key)), got, r["assessment"]))


def apply(packets, built, regs, log=None):
    for host, rows in built.items():
        verify(packets[host], rows, regs[host])
    for host, rows in built.items():
        path = packets[host] / "independent-evidence.json"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(merged(packets[host], rows), indent=1))
        tmp.chmod(0o600)
        os.replace(str(tmp), str(path))
    stub = lambda *_, **__: {"verdict": "unsure", "issue_type": "other", "reason": "operator evidence rerun"}
    with (fra.EVROOT / "foundation-renewal-auto.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # the 10:00 review still running: try later
        from maintenance_review import save_followup_view
        previous = {p: set(p.glob("auto-review-*.json")) for p in packets.values() if p}
        result = fra.run_once(reviewer=stub, apply=True)
        for packet, seen in previous.items():
            for audit in sorted(set(packet.glob("auto-review-*.json")) - seen):
                try:
                    save_followup_view(packet, audit)
                except (OSError, ValueError, KeyError, TypeError):
                    print("Warning: local follow-up view unavailable. Preserve the original audit.")
    ok = result["held"] == 0 and result["pending"] == 0 and not result.get("changed")
    note = "reviewed=%d renewed=%d held=%d evidence_pending=%d packets=%d" % (
        result["reviewed"], result["renewed"], result["held"], result["pending"], result["packets"])
    if result.get("changed"):
        note += " changed_since_packet=%d" % result["changed"]
    import job_status
    job_status.record("foundationrenewalauto", ok, note)
    for notice in (result.get("new_cases") or []) + (result.get("alerts") or []):   # as main() does
        fra.renewal.notify(notice)
    log = fra.EVROOT / "renewal-operator-log.jsonl" if log is None else Path(log)
    with log.open("a") as f:
        for host, rows in built.items():
            for r in rows:
                f.write(json.dumps({"t": datetime.now().isoformat(timespec="seconds"), "packet": packets[host].name,
                                    "record": r["record"], "assessment": r["assessment"], "by": r["reviewer"]}) + "\n")
    log.chmod(0o600)
    return note


def main(argv=None):
    a = (argv if argv is not None else sys.argv[1:])
    if not a or a[0] not in ("list", "show", "grep", "check", "apply"):
        print(__doc__)
        return 2
    packets = {h: packet_for(h) for h in ("cumulus", "cirrus")}
    if a[0] == "list":
        if review_running():
            print("the automatic review is still running; list again later")
            return 3
        for host, packet in packets.items():
            if packet is None:
                print("%s: no packet under %d h old" % (host, FRESH_H))
                continue
            if not list(packet.glob("auto-review-*.json")):
                print("%s: %s has no automatic review yet" % (host, packet.name))
                continue
            keys = pending(packet)
            print("%s: %s, %d pending" % (host, packet.name, len(keys)))
            for key in keys:
                if off_limits(packet, key):
                    print("  %s %s[%d]: protected, left for Buddy" % key)
                else:
                    print("  %s %s[%d]: %d case(s)" % (key + (len(cases_for(packet, key)),)))
        return 0
    if a[0] in ("show", "grep"):
        host, key = a[1], (a[2], a[3], int(a[4]))
        if (protected(key[0]) or packets.get(host) is None or key not in pending(packets[host])
                or off_limits(packets[host], key)):
            print("refused: protected, no fresh packet, or not pending")
            return 1
        ev = [evidence(c) for c in cases_for(packets[host], key)]
        if a[0] == "grep":
            text = ev[int(a[5])][a[6]]
            for m in re.finditer(a[7], text):
                s = max(0, m.start() - 150)
                print("@%d: %s" % (m.start(), text[s:m.end() + 250].replace("\n", " / ")))
        elif len(a) == 5:
            for n, (c, e) in enumerate(zip(cases_for(packets[host], key), ev)):
                print(n, c.splitlines()[0][:200], {f: len(e.get(f) or "") for f in FIELDS})
        else:
            text = ev[int(a[5])][a[6]]
            start = int(a[7]) if len(a) > 7 else 0
            start = len(text) + start if start < 0 else start
            print(text[start:start + (int(a[8]) if len(a) > 8 else 6000)])
        return 0
    p = argparse.ArgumentParser()
    p.add_argument("cmd")
    p.add_argument("--by", required=True)
    p.add_argument("file")
    args = p.parse_args(a)
    hosts = {s.get("host") for s in json.loads(Path(args.file).read_text()) if isinstance(s, dict)}
    regs = {h: registry(h) for h in hosts if h in packets}
    try:
        built = build(json.loads(Path(args.file).read_text()), args.by, packets, regs)
        for host, rows in built.items():
            verify(packets[host], rows, regs[host])
    except ValueError as exc:
        print("refused:", exc)
        return 1
    if args.cmd == "check":
        print("ok: %d row(s) pass evidence_check; nothing written" % sum(map(len, built.values())))
        return 0
    print(apply(packets, built, regs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
