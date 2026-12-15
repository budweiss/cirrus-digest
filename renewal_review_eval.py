#!/usr/bin/env python3
"""
renewal_review_eval.py  (S735, 2026-12-12)
===============================================================================
Score the two local renewal reviewers against verdicts sessions already made.
Step 1 of docs/proposals/RENEWAL-REVIEW-IMPROVEMENT-2026-12-12.md (Cowork repo).

  build    Collect operator assessments (independent-evidence.json) and session
           decisions (decisions.json rows with a non-automatic rationale) from
           ~/model-evaluation into a labelled set: clear or defect, per packet
           and record. The set holds packet names, record keys, case hashes and
           labels only, never answers, so it can live in the repo.
  score    Replay the current reviewers (foundation_renewal_auto.model_review:
           Qwen and GPT-OSS through the CUMULUS1 renewal worker, no cloud) on
           the set, apply the production rule (all pass, or a single objection
           cleared on re-check), and count false alarms and missed defects.
           --historic scores the votes stored in the original automatic
           reviews instead, with no model calls.

Packets are only read. Results that include reviewer reasons stay on this box
(~/model-evaluation/reviewer-eval/<stamp>/results.json, mode 0600); stdout
carries record names, labels and counts only.

  python3 renewal_review_eval.py build
  python3 renewal_review_eval.py score --historic
  python3 renewal_review_eval.py score --unchanged
  python3 renewal_review_eval.py score --max-items 40 --stop-at 03:30
  python3 renewal_review_eval.py --selftest
"""
import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

EVROOT = Path.home() / "model-evaluation"
TESTSET = Path(__file__).resolve().parent / "config" / "renewal-review-testset.json"
AUTO_RATIONALES = ("Two local models passed", "Independent operator evidence",
                   "All exact HOA retention")
AUTO_SUFFIX = re.compile(r"-auto-\d+$")
# Buddy's decisions where the label sources disagree; build() applies them so a
# rebuild cannot silently restore the old label.
RELABELS = {
    # 12-15 (S750): a Markdown fence around complete JSON is acceptable where the
    # instructions say only "ONLY JSON / no prose" and never ban fences; these two
    # 10-21 operator holds rested on that alone. The variety record is the same case
    # (one fenced answer, "ONLY a JSON array, no prose", no fence ban), found after the
    # step 3 replay.
    ("renewal-20261021-0751-cumulus", "foundation:halftime:catalogue:program", "evaluations", 0): "clear",
    ("renewal-20261021-0751-cumulus", "foundation:halftime:catalogue:variety", "evaluations", 0): "clear",
    ("renewal-20261021-0751-cumulus", "foundation:research:decompose", "evaluations", 0): "clear",
}
ITEM_KEYS = {"packet", "record", "label", "sources", "case_sha256", "n_cases", "historic"}
QUIET_END = "10:30"


def base_name(name):
    return AUTO_SUFFIX.sub("", name)


def _rows(data, key=None):
    if isinstance(data, dict):
        data = data.get(key) if key else None
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def _load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def collect(root):
    """{(base packet, route, field, index): {"labels", "sources", "dirs"}} from verdict files."""
    found = {}

    def add(d, record, label, source):
        if len(record) != 3 or not all(isinstance(x, (str, int)) for x in record):
            return
        e = found.setdefault((base_name(d.name),) + tuple(record),
                             {"labels": set(), "sources": set(), "dirs": set()})
        e["labels"].add(label)
        e["sources"].add(source)
        e["dirs"].add(d.name)

    for d in sorted(p for p in root.glob("renewal-*") if p.is_dir()):
        for r in _rows(_load(d / "independent-evidence.json")):
            if r.get("assessment") in ("clear", "confirmed_defect"):
                add(d, list(r.get("record") or []),
                    "clear" if r["assessment"] == "clear" else "defect", "operator")
        for r in _rows(_load(d / "decisions.json"), "records"):
            if (r.get("approved") in (True, False)
                    and not str(r.get("rationale") or "").startswith(AUTO_RATIONALES)):
                add(d, [r.get("route"), r.get("field"), r.get("index")],
                    "clear" if r["approved"] else "defect", "session")
    return found


def historic(root, base, record):
    """Votes from the first automatic review of this record in this packet, or None."""
    for f in sorted(root.glob(base + "*/auto-review-*.json"), key=lambda p: p.name):
        if base_name(f.parent.name) != base:
            continue
        for x in _rows(_load(f), "details"):
            if list(x.get("record") or []) == list(record) and x.get("verdicts"):
                return {"votes": dict(Counter(x["verdicts"])),
                        "rechecks": [r.get("verdict") for r in x.get("rechecks") or []
                                     if isinstance(r, dict)]}
    return None


def decide(verdicts, rechecks):
    """The production rule (review_packet + S724 lone_objection_cleared)."""
    if verdicts and all(v == "pass" for v in verdicts):
        return "renew"
    if rechecks and all(v == "pass" for v in rechecks):
        return "renew"
    return "hold"


def outcome(label, predicted):
    return {("clear", "renew"): "correct_renew", ("clear", "hold"): "false_alarm",
            ("defect", "hold"): "caught", ("defect", "renew"): "missed_defect"}[(label, predicted)]


def decision_item(d, record):
    item = [r for r in _rows(_load(d / "decisions.json"), "records")
            if [r.get("route"), r.get("field"), r.get("index")] == list(record)]
    if len(item) != 1:
        raise ValueError("record not in decisions")
    return item[0]


def build_cases(d, record, fra):
    item = decision_item(d, record)
    heading = "# %s  %s[%d]  " % tuple(record)
    matched = [v for h, v in fra.packet_sections(d).items() if h.startswith(heading)]
    if len(matched) != 1:
        raise ValueError("record not in packet")
    return fra.complete_cases(d, item, matched[0])


def packet_host(name):
    m = re.search(r"-(cumulus|cirrus)(?:-|$)", name)
    if not m:
        raise ValueError("packet host unknown")
    return m.group(1)


def unchanged_flags(d, record, fra):
    """S750: per case, is NEW identical to the approved PRIOR? Also returns the rows."""
    rows = fra.fixture_rows(d, decision_item(d, record))
    return [row["response"] == prior["prior"] for _f, row, prior in rows], rows


def build(root, out, fra):
    found = collect(root)
    items, skipped = [], Counter()
    for key, e in sorted(found.items(), key=lambda kv: [str(x) for x in kv[0]]):
        base, record = key[0], list(key[1:])
        if len(e["labels"]) != 1:
            skipped["conflicting labels"] += 1
            continue
        cases = None
        for name in [base] + sorted(e["dirs"] - {base}):
            d = root / name
            if not d.is_dir():
                continue
            try:
                cases = build_cases(d, record, fra)
                packet = name
                break
            except (OSError, KeyError, ValueError, TypeError, IndexError):
                continue
        if not cases:
            skipped["evidence not readable in the current format"] += 1
            continue
        label = e["labels"].pop()
        if key in RELABELS:
            label, e["sources"] = RELABELS[key], e["sources"] | {"buddy"}
        items.append({"packet": packet, "record": record, "label": label,
                      "sources": sorted(e["sources"]), "case_sha256": fra.case_hashes(cases),
                      "n_cases": len(cases), "historic": historic(root, base, record)})
    write_json(out, items, mode=0o644)
    return items, skipped


def write_json(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp-%d" % os.getpid())
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def matching(items, texts):
    """Keep items whose "packet route:field:index" contains any of texts."""
    if not texts:
        return items
    return [i for i in items if any(x in "%s %s" % (i["packet"], ":".join(str(r) for r in i["record"]))
                                    for x in texts)]


def quiet(now_hm, stop_at):
    """No replay from --stop-at until 10:30: the 04:40/04:50 builders and the
    10:00 production review use the same local models."""
    return bool(stop_at) and stop_at <= now_hm < QUIET_END


def order(items):
    """Alternate defect and clear records, each side led by the ones the original
    reviewers split on, so a capped run measures both missed defects and false alarms."""
    def split(i):
        h = i.get("historic") or {}
        return len(h.get("votes") or {}) > 1
    sides = [sorted((i for i in items if i["label"] == lab), key=lambda i: not split(i))
             for lab in ("defect", "clear")]
    out = []
    for n in range(max(len(s) for s in sides) if items else 0):
        out += [s[n] for s in sides if n < len(s)]
    return out


def summarize(rows):
    c = Counter(r["outcome"] for r in rows)
    clear = c["correct_renew"] + c["false_alarm"]
    defect = c["caught"] + c["missed_defect"]
    return {"scored": len(rows), "clear": clear, "defect": defect,
            "false_alarms": c["false_alarm"], "missed_defects": c["missed_defect"],
            "false_alarm_rate": round(c["false_alarm"] / clear, 3) if clear else None,
            "caught_rate": round(c["caught"] / defect, 3) if defect else None}


def score_historic(items):
    rows = []
    for i in items:
        h = i.get("historic")
        if not h:
            continue
        verdicts = [v for v, n in h["votes"].items() for _ in range(n)]
        predicted = decide(verdicts, h.get("rechecks") or [])
        rows.append({"record": i["record"], "packet": i["packet"], "label": i["label"],
                     "predicted": predicted, "votes": h["votes"],
                     "outcome": outcome(i["label"], predicted)})
    return rows


def score_unchanged(items, root, fra):
    """S750: what skipping answers identical to the approved PRIOR would do.

    No model calls. Measured 12-15: it renews a confirmed defect (10-21 fenced
    programme answer), so production does not skip them; kept to re-measure."""
    rows, skipped = [], Counter()
    for i in items:
        d = root / i["packet"]
        try:
            cases = build_cases(d, i["record"], fra)
            flags, _ = unchanged_flags(d, i["record"], fra)
        except (OSError, KeyError, ValueError, TypeError, IndexError):
            skipped["packet no longer readable"] += 1
            continue
        if fra.case_hashes(cases) != i["case_sha256"]:
            skipped["evidence changed since labelling"] += 1
            continue
        rows.append({"record": i["record"], "packet": i["packet"], "label": i["label"],
                     "cases": len(flags), "unchanged": sum(flags)})
    return rows, skipped


def score_live(items, root, fra, max_items, stop_at, outdir, registries):
    """Replay production's vote (fra.review_cases, S750): a format-only fail clears
    where the route's own validator accepts NEW. Reviewer verdicts only; mechanical
    and operator gates are not applied, as in the S735 baseline."""
    rows, skipped = [], Counter()
    for i in order(items)[:max_items]:
        if quiet(datetime.now().strftime("%H:%M"), stop_at):
            skipped["stopped at --stop-at"] += 1
            break
        d = root / i["packet"]
        try:
            cases = build_cases(d, i["record"], fra)
            fixtures = fra.fixture_rows(d, decision_item(d, i["record"]))
            registry = registries[packet_host(i["packet"])]
        except (OSError, KeyError, ValueError, TypeError, IndexError):
            skipped["packet no longer readable"] += 1
            continue
        if fra.case_hashes(cases) != i["case_sha256"]:
            skipped["evidence changed since labelling"] += 1
            continue
        accepted = [fra.production_accepts(registry, i["record"][0], row) for _f, row, _p in fixtures]
        started = time.time()
        cleared, results, rechecks = fra.review_cases(cases, fra.packet_review, accepted)
        predicted = "renew" if cleared else "hold"
        row = {"record": i["record"], "packet": i["packet"], "label": i["label"],
               "predicted": predicted, "votes": dict(Counter(r["verdict"] for r in results)),
               "issues": sorted({r.get("issue_type", "other") for r in results} - {"none"}),
               "accepted": sum(accepted),
               "format_cleared": sum(bool(r.get("format_cleared")) for r in results),
               "outcome": outcome(i["label"], predicted), "seconds": round(time.time() - started),
               "reviews": results, "rechecks": rechecks}
        rows.append(row)
        write_json(outdir / "results.json", {"rows": rows, "summary": summarize(rows)})
        print("%-14s %-6s %-5s votes=%s %s" % (row["outcome"], row["label"], row["predicted"],
              row["votes"], ":".join(str(x) for x in row["record"])), flush=True)
    return rows, skipped


def selftest():
    ok = True

    def check(name, got, want):
        nonlocal ok
        good = got == want
        ok &= good
        print(("PASS " if good else "FAIL ") + name + ("" if good else " got=%r want=%r" % (got, want)))

    with tempfile.TemporaryDirectory() as t:  # T32: never the live evaluation root
        root = Path(t)
        a = root / "renewal-20990101-0440-cumulus"
        b = root / "renewal-20990101-0440-cumulus-auto-20990101100000"
        c = root / "renewal-20990102-0440-cumulus-s999-review"
        for d in (a, b, c):
            d.mkdir()
        ev = [{"record": ["r:a", "evaluations", 0], "assessment": "clear"},
              {"record": ["r:b", "evaluations", 1], "assessment": "confirmed_defect"},
              {"record": ["r:e", "evaluations", 0], "assessment": "clear"}]
        (a / "independent-evidence.json").write_text(json.dumps(ev))
        (b / "independent-evidence.json").write_text(json.dumps(ev[:1]))
        (a / "decisions.json").write_text(json.dumps({"records": [
            {"route": "r:e", "field": "evaluations", "index": 0, "approved": False,
             "rationale": "read: invented a date"},
            {"route": "r:d", "field": "evaluations", "index": 0, "approved": True,
             "rationale": "Two local models passed every exact prior fixture."}]}))
        (c / "decisions.json").write_text(json.dumps([
            {"route": "r:c", "field": "judge_evaluations", "index": 2, "approved": True,
             "rationale": "read every case"}, "not a dict"]))
        (b / "auto-review-20990101100000.json").write_text(json.dumps({"details": [
            {"record": ["r:a", "evaluations", 0], "verdicts": ["pass", "fail", "pass", "pass"],
             "rechecks": [{"verdict": "pass"}, {"verdict": "pass"}]}]}))
        found = collect(root)
        check("auto copy folds into its packet", found[(a.name, "r:a", "evaluations", 0)]["dirs"],
              {a.name, b.name})
        check("operator defect", found[(a.name, "r:b", "evaluations", 1)]["labels"], {"defect"})
        check("automatic rationale ignored", (a.name, "r:d", "evaluations", 0) in found, False)
        check("list-shaped session decisions", found[(c.name, "r:c", "judge_evaluations", 2)]["labels"],
              {"clear"})
        check("conflict kept visible", found[(a.name, "r:e", "evaluations", 0)]["labels"],
              {"clear", "defect"})
        h = historic(root, a.name, ["r:a", "evaluations", 0])
        check("historic votes from the auto copy", h, {"votes": {"pass": 3, "fail": 1},
                                                      "rechecks": ["pass", "pass"]})
        check("historic none for unknown record", historic(root, a.name, ["r:x", "evaluations", 0]), None)

        class FakeFra:  # build() against stub evidence: hashes only, no answers kept
            @staticmethod
            def packet_sections(d):
                return {"# r:a  evaluations[0]  x": ["case-a"], "# r:b  evaluations[1]  x": ["case-b"],
                        "# r:c  judge_evaluations[2]  x": ["case-c"]}

            @staticmethod
            def complete_cases(d, item, visible):
                if item["route"] == "r:b":
                    raise KeyError("evidence_file")
                return ["SECRET ANSWER " + v for v in visible]

            @staticmethod
            def case_hashes(cases):
                return ["h%d" % len(x) for x in cases]

        (a / "decisions.json").write_text(json.dumps({"records": [
            {"route": "r:a", "field": "evaluations", "index": 0, "approved": None},
            {"route": "r:b", "field": "evaluations", "index": 1, "approved": None},
            {"route": "r:e", "field": "evaluations", "index": 0, "approved": False,
             "rationale": "read: invented a date"}]}))
        out = root / "set.json"
        RELABELS[(a.name, "r:a", "evaluations", 0)] = "defect"
        try:
            items, skipped = build(root, out, FakeFra)
        finally:
            del RELABELS[(a.name, "r:a", "evaluations", 0)]
        check("Buddy's relabel survives a rebuild", [(i["label"], "buddy" in i["sources"])
              for i in items if i["record"][0] == "r:a"], [("defect", True)])
        check("build keeps readable, unconflicted records", [i["record"][0] for i in items], ["r:a", "r:c"])
        check("build counts what it skipped", dict(skipped),
              {"conflicting labels": 1, "evidence not readable in the current format": 1})
        stored = out.read_text()
        check("labelled set holds no answers", "SECRET" in stored, False)
        check("labelled set keys", all(set(i) == ITEM_KEYS for i in json.loads(stored)), True)

    check("decide unanimous", decide(["pass"] * 4, []), "renew")
    check("decide lone objection cleared", decide(["pass", "fail", "pass", "pass"], ["pass", "pass"]), "renew")
    check("decide re-check not cleared", decide(["pass", "fail", "pass", "pass"], ["pass", "unsure"]), "hold")
    check("decide two fails", decide(["fail", "fail", "pass", "pass"], []), "hold")
    check("decide no votes", decide([], []), "hold")

    check("packet host", [packet_host(n) for n in ("renewal-20261208-0441-cumulus",
          "renewal-20261126-0440-cumulus-s687-devreview-cleared", "renewal-20261212-0450-cirrus")],
          ["cumulus", "cumulus", "cirrus"])
    rows = [{"outcome": o} for o in ("correct_renew", "false_alarm", "caught", "missed_defect", "caught")]
    check("summary", summarize(rows), {"scored": 5, "clear": 2, "defect": 3, "false_alarms": 1,
                                       "missed_defects": 1, "false_alarm_rate": 0.5, "caught_rate": 0.667})
    check("quiet window", [quiet(t, "03:30") for t in ("03:29", "03:30", "10:29", "10:30", "23:59")],
          [False, True, True, False, False])
    check("alternate labels, split votes first", [i["record"] for i in order([
        {"record": "c", "label": "clear", "historic": None},
        {"record": "s", "label": "clear", "historic": {"votes": {"pass": 3, "fail": 1}}},
        {"record": "d", "label": "defect", "historic": None},
        {"record": "e", "label": "defect", "historic": None},
        {"record": "f", "label": "defect", "historic": None}])], ["d", "s", "e", "c", "f"])
    check("order of nothing", order([]), [])
    check("match filter", [i["record"][0] for i in matching([
        {"packet": "renewal-20261208-0441-cumulus", "record": ["r:a", "evaluations", 0]},
        {"packet": "renewal-20261021-0751-cumulus", "record": ["r:b", "evaluations", 1]}],
        ["r:b:evaluations:1"])], ["r:b"])
    check("no match filter keeps all", len(matching([{"packet": "p", "record": ["r"]}], [])), 1)
    check("historic scoring", [r["outcome"] for r in score_historic([
        {"record": ["r"], "packet": "p", "label": "clear", "historic": {"votes": {"pass": 2, "fail": 2}}},
        {"record": ["r"], "packet": "p", "label": "defect", "historic": {"votes": {"pass": 4}}},
        {"record": ["r"], "packet": "p", "label": "defect", "historic": None}])],
        ["false_alarm", "missed_defect"])
    return ok


def main():
    if "--selftest" in sys.argv[1:] or "selftest" in sys.argv[1:2]:
        return 0 if selftest() else 1
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[3])
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--out", type=Path, default=TESTSET)
    s = sub.add_parser("score")
    s.add_argument("--testset", type=Path, default=TESTSET)
    s.add_argument("--historic", action="store_true")
    s.add_argument("--unchanged", action="store_true",
                   help="no model calls: what skipping answers identical to the approved one would renew")
    s.add_argument("--max-items", type=int, default=40)
    s.add_argument("--match", action="append", default=[],
                   help="only records whose 'packet route:field:index' contains this; repeatable")
    s.add_argument("--stop-at", default="03:30", help="local HH:MM, morning; before the 04:40 builders")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import foundation_renewal_auto as fra
    if args.cmd == "build":
        items, skipped = build(EVROOT, args.out, fra)
        c = Counter(i["label"] for i in items)
        print("labelled set: %d records (%d clear, %d defect), %d cases, %d with stored votes -> %s"
              % (len(items), c["clear"], c["defect"], sum(i["n_cases"] for i in items),
                 sum(1 for i in items if i["historic"]), args.out))
        print("sources:", dict(Counter(s for i in items for s in i["sources"])))
        print("skipped:", dict(skipped))
        return 0
    items = matching(json.loads(args.testset.read_text()), args.match)
    if args.historic:
        rows = score_historic(items)
        for r in rows:
            if r["outcome"] in ("false_alarm", "missed_defect"):
                print("%-14s votes=%s %s" % (r["outcome"], r["votes"], ":".join(str(x) for x in r["record"])))
        print("historic votes:", json.dumps(summarize(rows)))
        return 0
    if args.unchanged:
        rows, skipped = score_unchanged(items, EVROOT, fra)
        c = Counter((r["label"], "all" if r["unchanged"] == r["cases"] else
                     "some" if r["unchanged"] else "none") for r in rows)
        for r in rows:
            if r["label"] == "defect" and r["unchanged"] == r["cases"]:
                print("MISSED defect (all unchanged): %s %s" % (r["packet"], ":".join(str(x) for x in r["record"])))
        print("unchanged answers:", json.dumps({"%s_%s" % k: v for k, v in sorted(c.items())}),
              "cases unchanged: %d of %d" % (sum(r["unchanged"] for r in rows), sum(r["cases"] for r in rows)),
              "skipped:", dict(skipped))
        return 0
    registries = {"cirrus": json.loads(fra.renewal.REGISTRY.read_text()),
                  "cumulus": json.loads(fra.command(
                      ["ssh", "-o", "BatchMode=yes", "cumulus1", "cat",
                       "/home/buddy/cirrus-digest/config/model_capabilities.json"], "read CUMULUS registry"))}
    outdir = EVROOT / "reviewer-eval" / datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir.mkdir(parents=True, mode=0o700)
    with (EVROOT / "reviewer-eval" / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # one replay at a time
        with (EVROOT / "foundation-renewal-auto.lock").open("a") as prod:
            try:  # never start while the production review runs; release at once
                fcntl.flock(prod, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(prod, fcntl.LOCK_UN)
            except BlockingIOError:
                print("production renewal review is running; not starting")
                return 2
        rows, skipped = score_live(items, EVROOT, fra, args.max_items, args.stop_at, outdir, registries)
    print("live replay:", json.dumps(summarize(rows)), "skipped:", dict(skipped), "->", outdir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
