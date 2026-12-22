#!/usr/bin/env python3
"""foundation_renewal.py -- the automated half of the weekly approval renewal (S316).

Buddy, S316: "automate the renewal". Reviewed foundation approvals are valid for
7 days (his choice, S315). The RUN half now runs itself: recover each approved
record's exact prior fixtures, re-run them, pre-check the gates, and lay every
fresh answer beside the previously approved one. The separate CIRRUS auto-review
can write explicit decisions for unanimous local passes; uncertain records still
need a session. The installer refuses any record left undecided.

Daily on each box (CUMULUS 04:40 systemd timer, CIRRUS 04:50 LaunchDaemon):
  * finds the earliest expiry among the LIVE approvals this box is responsible
    for -- enabled route, approved record, and for a local slot only the model
    it serves now. Cloud records are tested only on CUMULUS: they are identical
    on both boxes (S315 verified 47/47) and CUMULUS cannot ssh to CIRRUS;
  * nothing due (DUE_H below): records "next renewal due ..." and exits;
  * otherwise: tests the due approvals only (S809) into
    ~/model-evaluation/renewal-<stamp>/, writes PACKET.txt and decisions.json
    (every record approved=null), and Telegrams Buddy the deadline;
  * a packet under 12 h old for the same expiry: one reminder, no re-run (it
    must still be under 20 h at the next 10:00 review; the installer accepts
    evidence under 24 h old), unless a due approval changed since, as after a
    contract repin: then it re-runs;
  * past expiry: says so in the alert and marks the job unhealthy.

  python3 foundation_renewal.py                    # the daily check
  python3 foundation_renewal.py --force            # test every approval now, due or not
  python3 foundation_renewal.py --plan             # what a run would do; no model calls
  python3 foundation_renewal.py install HOST check|apply DIR [DIR ...]
  python3 foundation_renewal.py verify  HOST DIR [DIR ...]
  python3 foundation_renewal.py selftest

Ported from docs/evaluations/s287-renewal and s315-renewal (the reviewed
scripts); every installer guard is kept.
"""
import copy
import hashlib
import inspect
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
REGISTRY = HERE / "config" / "model_capabilities.json"
CREDS = HERE / "config" / "credentials.json"
EVROOT = Path.home() / "model-evaluation"
STATE = EVROOT / "renewal-state.json"
WINDOW_H = 72        # allow unattended review and a retry before expiry
STALE_H = 20         # re-run a packet older than this (installer accepts < 24 h)
# S613: the 10:00 auto-review treats a packet over STALE_H as stale, so the
# daily build may reuse one only if it is still fresh at the next morning's
# review. Reusing anything under STALE_H let an 11:23 hand-forced packet be
# "reminded" at 04:40 (17 h) and then refused at 10:00 (23 h). Under 12 h,
# every packet built before 16:40 is rebuilt and one built after 14:00 is fresh.
REUSE_H = 12
# S809 (Buddy, 12-22: "Test only due ones"): every run re-tested all 46 approvals,
# about $6.60 a day, though the review skips any that is not due. A review counts
# an approval as due WINDOW_H before expiry, at any time while the packet is under
# STALE_H old, so the run must cover both. A plain 72 h would drop one of the three
# tries: an approval tested at 04:40:20 expires 72 h and 20 s after a 04:40 run.
DUE_H = WINDOW_H + STALE_H
# Buddy, 12-16 (S761) and again 12-21: this approval lapses, no repair budget. Its date
# is advisory, so the job keeps using it; testing it daily only cost money (S809).
# (route, field, provider): this builder leaves out a record that expired before then.
# Any later expiry, as after a requalification, brings it back. It is not a hold: it
# also drops out of the stuck list and the morning brief.
LET_LAPSE = {("foundation:business-idea-ideate", "evaluations", "anthropic"): 1797638400}  # 2026-12-19 00:00 UTC
VALIDITY_S = 7 * 86400
LOCAL = ("ollama", "vllm")
CLOUD = ("anthropic", "kimi")
PY = sys.executable
# evidence written before this harness recorded max_tokens (S313's STRATUS run);
# the value is the caller's real one (stratus_monthly: max_tokens=4000)
MAX_TOKENS_DEFAULT = {"stratus:monthly": 4000}
sha = lambda b: hashlib.sha256(b).hexdigest()


def on_cumulus():
    return socket.gethostname() == "cumulus1"


def providers_here():
    return CLOUD + ("vllm",) if on_cumulus() else ("ollama",)


def log(msg):
    print("[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


# ── what is live, and when does it expire ─────────────────────────────────────
def live_records(projects, providers, served):
    """(route, field, index, record) for every approval this box must renew."""
    for key, route in projects.items():
        if not isinstance(route, dict) or route.get("enabled") is not True:
            continue
        for field in ("evaluations", "judge_evaluations"):
            for i, e in enumerate(route.get(field, [])):
                if e.get("approved") is not True or e.get("id") not in providers:
                    continue
                if e.get("expires_at", float("inf")) < LET_LAPSE.get((key, field, e["id"]), 0):
                    continue
                # S710: a route that names its own local endpoint is served by it
                if e["id"] in LOCAL and served.get("%s/%s" % (key, e["id"]), served.get(e["id"])) != e.get("model"):
                    continue          # a model this slot no longer serves lapses (S315)
                yield key, field, i, e


def packet_covers(out_dir, projects, providers, served, now):
    """Does this packet hold every due approval exactly as it is now? (S809)

    A repin or a corrected date after the packet was built makes it useless for
    that record. DUE_H - REUSE_H: a record the packet rightly left out cannot be
    this close while the packet is young enough to reuse.
    """
    d = Path(out_dir or "/nonexistent")
    held = {r.get("old_record_sha256") for f in [*d.glob("manifest-*.json"), d / "hoa-retention.json"]
            for r in load(f, []) or []}
    return all(sha(json.dumps(e, sort_keys=True).encode()) in held
               for *_, e in live_records(projects, providers, served)
               if e.get("expires_at", 0) <= now + (DUE_H - REUSE_H) * 3600)


def earliest_expiry(projects, providers, served):
    ex = [e.get("expires_at", 0) for *_, e in live_records(projects, providers, served)]
    return min(ex) if ex else None


def strict_expiry(projects, providers, served):
    """Earliest expiry that actually refuses a route. Advisory dates (S524) only
    warn, so a record held on purpose must not report EXPIRED every day (S542)."""
    from capability_admission import expiry_is_advisory
    ex = [e.get("expires_at", 0) for key, *_, e in live_records(projects, providers, served)
          if not expiry_is_advisory(key.split(":", 1)[-1])]
    return min(ex) if ex else None


def decide(now, earliest, state):
    """wait / remind / run / none. Pure, so the selftest can pin it."""
    if earliest is None:
        return "none"
    if earliest - now > DUE_H * 3600:
        return "wait"
    last = state.get("last_run_at")
    if last and now - last < REUSE_H * 3600 and state.get("last_run_for") == earliest:
        return "remind"
    return "run"


def served_models(creds, providers, projects=None):
    import capability_health as H
    from capability_registry import local_endpoint_creds
    out = {}
    for p in providers:
        if p in LOCAL:
            try:
                out[p] = H.observe(creds, p).get("model")
            except Exception:
                out[p] = None
    # S710: a route may name its own local endpoint (the alopecia brief's `vllm` is
    # Qwen on CUMULUS2, the box's is GPT-OSS). Its records are served, or lapse, by
    # that endpoint alone, under the key "route/provider"; never the box default.
    for key, route in (projects or {}).items():
        if not isinstance(route, dict) or route.get("enabled") is not True or not route.get("local_endpoints"):
            continue
        names = route["local_endpoints"] if isinstance(route["local_endpoints"], dict) else {}
        for p in names:
            if p in LOCAL and p in providers:
                try:
                    out["%s/%s" % (key, p)] = H.observe(dict(creds, **local_endpoint_creds(route)), p).get("model")
                except Exception:
                    out["%s/%s" % (key, p)] = None
    return out


# ── the run half ──────────────────────────────────────────────────────────────
def evidence_index(root=EVROOT):
    """sha -> path for every JSON under root, and fixture_id -> body for rows
    that carry their own text (S290-style evidence stores ids only)."""
    index, bodies = {}, {}
    for p in root.rglob("*.json"):
        try:
            raw = p.read_bytes()
            rows = json.loads(raw)
        except (OSError, ValueError):
            continue
        index.setdefault(sha(raw), p)
        for r in rows if isinstance(rows, list) else []:
            g = _body(r)
            if g:
                bodies[sha(json.dumps(g, sort_keys=True).encode())] = g
    return index, bodies


def _body(r):
    """The fixture a row was run on, or None."""
    if not isinstance(r, dict) or not {"case", "system", "user"} <= set(r):
        return None
    mt = r.get("max_tokens") or MAX_TOKENS_DEFAULT.get(r.get("task", ""))
    if not mt:
        return None
    body = {"case": r["case"], "system": r["system"], "user": r["user"], "max_tokens": mt}
    if "private_workflow_input" in r or "private_workflow_version" in r:
        if (r.get("private_workflow_version") != "public-generation-private-review-v1"
                or not isinstance(r.get("private_workflow_input"), str)
                or not r["private_workflow_input"].strip()):
            return None
        body.update(private_workflow_input=r["private_workflow_input"],
                    private_workflow_version=r["private_workflow_version"])
    return body


def build_manifest(projects, providers, served, index, bodies, due_before=None):
    """The fixtures to run. due_before (epoch) leaves out approvals that expire later."""
    out, missing = [], []
    for task, field, i, e in live_records(projects, providers, served):
        if not task.startswith("foundation:"):
            continue                          # hoa_screening: its own deterministic check
        if due_before is not None and e.get("expires_at", 0) > due_before:
            continue
        group = []
        for name, h in (e.get("evidence_files") or {}).items():
            p = index.get(h)
            if not p:
                missing.append((task, field, e["id"], name)); continue
            for r in load(p, []):
                if not isinstance(r, dict):
                    continue
                if "system" not in r and r.get("fixture_id") in bodies and r.get("route") == task:
                    if r.get("prompt_sha256") == e["prompt_sha256"]:
                        group.append(bodies[r["fixture_id"]])
                    continue
                if r.get("provider") != e["id"] or sha(r.get("system", "").encode()) != e["prompt_sha256"]:
                    continue
                if r.get("task", task[11:]) != task[11:] or r.get("error_type"):
                    continue
                g = _body(dict(r, task=task[11:]))
                if g:
                    group.append(g)
        unique = {sha(json.dumps(g, sort_keys=True).encode()): g for g in group}
        if not unique:
            missing.append((task, field, e["id"], "no fixture rows")); continue
        for key, g in unique.items():
            out.append(dict(g, fixture_id=key, task=task[11:], route=task, field=field, index=i,
                            provider=e["id"], expected_model=e["model"],
                            old_record_sha256=sha(json.dumps(e, sort_keys=True).encode())))
    return out, missing


def qualification_shape_valid(case, text):
    """Check the promised response, not merely a tolerant consumer's parse.

    S478: exact JSON contracts and a judge's required sections must survive
    qualification. This is a format check, never a factual-quality verdict.
    The events route retains its separately authored wrapper allowance.
    """
    import foundation_contracts as F
    task, user = case['task'], case.get('private_workflow_input', case.get('user', ''))
    if not isinstance(text, str) or not text.strip():
        return False
    if task in ('billsnow', 'business-idea-estimate', 'research:decompose',
                'halftime:catalogue:program', 'halftime:catalogue:variety'):
        try:
            value = json.loads(text)
        except (ValueError, TypeError):
            return False
        expected = list if task.startswith('halftime:catalogue:') else dict
        if not isinstance(value, expected):
            return False
    if task == 'alopecia-brief':
        return F.valid(task, text, user)
    if task == 'intake-answer' and re.search(
            r'^\s*(?:#{1,6}\s|```|\|)|\*\*[^*\n]+\*\*', text, re.M):
        return False
    if case['field'] == 'judge_evaluations':
        return True  # Other judge contracts retain their existing check.
    return F.valid(task, text, user)


def synthesis_heading(raw, user):
    """Only the first line is supplied by assemble(). Keep all claims verbatim."""
    from alopecia_synthesis import _header, validate_synthesis
    head = _header(user)
    if not head or not validate_synthesis(raw, user):
        return raw
    title, sep, body = raw.partition("\n")
    if not sep or not re.fullmatch(r"Synthesis date: [0-9]{4}-[0-9]{2}-[0-9]{2}", title):
        return raw
    return "Synthesis date: " + head[0] + sep + body


def run_provider(manifest_path, provider, out_path, session):
    """Fresh inference evidence only (port of S287/S315 run_checks.py). No approval writes."""
    import capability_registry as C, capability_health as H, llm_providers as L, llm_budget as B
    import foundation_contracts as F
    creds = json.loads(CREDS.read_text())
    registry = json.loads(REGISTRY.read_text())
    cfg, box, ledger = B.resolve(creds, str(HERE))
    assert cfg and ledger
    cases = [x for x in json.loads(Path(manifest_path).read_text()) if x["provider"] == provider]
    out = Path(out_path)
    rows = json.loads(out.read_text()) if out.exists() else []
    done = {(x["route"], x["field"], x["index"], x["fixture_id"]) for x in rows
            if x.get("shape_valid") and x.get("identity_valid") and x.get("finish") not in ("length", "max_tokens")}
    for case in cases:
        if (case["route"], case["field"], case["index"], case["fixture_id"]) in done:
            continue
        route = registry["projects"][case["route"]]
        record = route[case["field"]][case["index"]]
        assert sha(json.dumps(record, sort_keys=True).encode()) == case["old_record_sha256"]
        assert record["prompt_sha256"] == sha(case["system"].encode())
        assert C.contract_digest(route, HERE) == record["contract_sha256"]
        # S710: the route's own local endpoint (registry `local_endpoints`), if any
        c = dict(creds, **route.get("provider_options", {}), **C.local_endpoint_creds(route))
        bud = dict(c.get("llm_budget") or {})
        # the ROUTE's per-call cap is a production limit; a qualification must still
        # run its long fixture (S287 and S315 both hit this)
        bud.update(pricing_path=str(HERE / "config/llm_pricing.json"), ledger_path=ledger,
                   per_session_usd=min(10. if provider == "anthropic" else 3., cfg["caps_usd"]["per_session"]),
                   per_call_usd=min(1., cfg["caps_usd"]["per_call"]))
        c["llm_budget"] = bud
        private = provider in LOCAL
        if private:
            c["llm_privacy"] = "LOCAL_ONLY"
        # S714: the same output budget the route's dispatch gives this provider (a local
        # endpoint's `output_tokens`), so a renewal qualifies the call production makes
        limit = C.endpoint_output_limit(provider, c, case["max_tokens"])
        row = dict(case, started_at=time.time())
        if limit != case["max_tokens"]:
            row["output_limit"] = limit
        try:
            raw = L.call(provider, case["system"], case["user"], c, max_tokens=limit, retries=0,
                         task=case["task"], session_id=session, privacy="LOCAL_ONLY" if private else None,
                         strict_accounting=True)
            health = H.observe(c, provider) if private else H.observe_cloud(c, provider)
            delivered = raw
            normalization_ok = True
            if (case['task'] == 'business-idea-ideate'
                    and case.get('private_workflow_version') == 'public-generation-private-review-v1'):
                from business_idea_ideate import normalize_demand_evidence
                prepared = normalize_demand_evidence(raw)
                normalization_ok = prepared is not None
                delivered = prepared if normalization_ok else raw
                row.update(raw_response=raw, format_normalized=normalization_ok and prepared != raw)
            if case['task'] == 'alopecia-synthesis' and case['field'] == 'evaluations':
                delivered = synthesis_heading(raw, case['user'])
                row.update(raw_response=raw, format_normalized=delivered != raw)
            if case['task'] == 'alopecia-brief':
                prepared = F.prepare_medical_brief(raw, case['user'])
                delivered = prepared if prepared is not None else raw
                row.update(raw_response=raw, raw_shape_valid=qualification_shape_valid(case, raw),
                           format_normalized=delivered != raw)
            row.update(response=delivered, model=L.last_model(), finish=L.last_finish_reason(), usage=L._LAST.usage,
                       health=health)
            row["shape_valid"] = normalization_ok and qualification_shape_valid(case, delivered)
            row["identity_valid"] = row["model"] == case["expected_model"]
        except Exception as ex:
            row.update(error_type=type(ex).__name__, error=str(ex)[:300])
        row["seconds"] = round(time.time() - row["started_at"], 2)
        rows.append(row)
        out.write_text(json.dumps(rows, indent=2) + "\n")
    log("%s: %d attempts, cost $%.2f" % (provider, len(rows), B.session_spent(session, ledger) or 0))


def hoa_check(out_dir, served, due_before=None):
    """Bill's HOA screening, deterministic (port of S315 hoa_retention.py)."""
    import llm_providers as L
    from hoa_leads import hoa_monitor as M
    from capability_health import observe
    reg = json.loads(REGISTRY.read_text())["projects"]
    recs = [(i, e) for i, e in enumerate(reg.get("hoa_screening", {}).get("evaluations", []))
            if e.get("approved") is True and e.get("id") == "vllm" and e.get("model") == served.get("vllm")
            and (due_before is None or e.get("expires_at", 0) <= due_before)]
    fixtures = next(EVROOT.rglob("s279-hoa-qualification.json"), None)
    if not recs or not fixtures:
        return []
    c = dict(json.loads(CREDS.read_text()), llm_privacy="LOCAL_ONLY", vllm_timeout=300)
    contract = sha((M.FILTER_INSTRUCTIONS + inspect.getsource(M.screening_format) + inspect.getsource(M._screening_user)
                    + inspect.getsource(M.parse_screening)).encode())
    out = []
    for index, old in recs:
        assert old["contract_sha256"] == contract and old["prompt_sha256"] == sha(M.FILTER_SYSTEM.encode())
        for r in json.loads(fixtures.read_text())["rows"]:
            at = time.time(); source = r["source"]
            raw = L.call("vllm", M.FILTER_SYSTEM, M._screening_user(source),
                         dict(c, vllm_response_format=M.screening_format(len(source))), max_tokens=8000, retries=0,
                         task="hoa-leads:screen-local", privacy="LOCAL_ONLY", session_id="renewal-hoa",
                         strict_accounting=True)
            rows = M.parse_screening(raw, len(source)); expect = [x["lead"] for x in r["decisions"]]
            out.append(dict(project="hoa_screening", index=index, case=r["case"], started_at=at, model=L.last_model(),
                            raw=raw, passed=rows is not None and [x["lead"] for x in rows] == expect,
                            expected=expect, actual=[x["lead"] for x in rows] if rows else None,
                            contract_sha256=contract, prompt_sha256=old["prompt_sha256"],
                            old_record_sha256=sha(json.dumps(old, sort_keys=True).encode()), health=observe(c, "vllm")))
    (Path(out_dir) / "hoa-retention.json").write_text(json.dumps(out, indent=2))
    return out


def gates(rows):
    latest = {}
    for r in rows:
        latest[(r["route"], r["field"], r["index"], r["fixture_id"])] = r
    bad = [r for r in latest.values() if not (r.get("shape_valid") and r.get("identity_valid")
                                               and not r.get("error_type") and r.get("finish") not in ("length", "max_tokens"))]
    return latest, bad


def grace_entries(out_dir, manifest):
    """P3 grace: records whose every manifest fixture passed all four mechanical
    gates in this run, plus HOA records whose every decision matched."""
    rows = [r for f in Path(out_dir).glob("run-*.json") for r in load(f, [])]
    latest, bad = gates(rows)
    failed = {(r["route"], r["field"], r["index"]) for r in bad}
    out = {}
    for case in manifest:
        key = (case["route"], case["field"], case["index"])
        row = latest.get(key + (case["fixture_id"],))
        if row is None:
            failed.add(key)
        if key in failed:
            out.pop(case["old_record_sha256"], None)
            continue
        entry = out.setdefault(case["old_record_sha256"], {
            "label": "%s/%s[%d]/%s" % (key + (case["provider"],)), "provider": case["provider"],
            "packet": Path(out_dir).name, "tested_at": row["started_at"]})
        entry["tested_at"] = min(entry["tested_at"], row["started_at"])
    hoa = load(Path(out_dir) / "hoa-retention.json", [])
    for i in sorted({r["index"] for r in hoa}):
        group = [r for r in hoa if r["index"] == i]
        if all(r.get("passed") is True for r in group) and len({r["old_record_sha256"] for r in group}) == 1:
            out[group[0]["old_record_sha256"]] = {
                "label": "hoa_screening/evaluations[%d]/vllm" % i, "provider": "vllm",
                "packet": Path(out_dir).name, "tested_at": min(r["started_at"] for r in group)}
    return out


def sync_cumulus_grace():
    """CIRRUS: cloud records are tested only on CUMULUS (identical records on
    both boxes), so adopt CUMULUS's cloud grace entries. Fails closed: if the
    copy cannot be read, CIRRUS keeps no cloud grace."""
    import approval_grace
    entries, revoked = {}, []
    try:
        proc = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "cumulus1", "cat",
                               "/home/buddy/cirrus-digest/config/approval-grace.json"],
                              capture_output=True, text=True, timeout=90)
        data = json.loads(proc.stdout) if proc.returncode == 0 else {}
        entries = {k: v for k, v in data.get("entries", {}).items()
                   if isinstance(v, dict) and v.get("source") == "cumulus" and v.get("provider") in CLOUD}
        revoked = [s for s in data.get("revoked", []) if isinstance(s, str)]
    except Exception as ex:
        log("grace sync from CUMULUS failed: %s" % type(ex).__name__)
    approval_grace.replace_source("cumulus", entries, revoked, path=REGISTRY.with_name("approval-grace.json"))
    return len(entries)


def write_packet(out_dir, host, projects, index):
    """PACKET.txt: every fresh answer beside the answer in the record's CURRENTLY
    APPROVED evidence; decisions.json with every record approved=null for the
    review process or a reviewing session to fill in."""
    prior = {}
    for key, route in projects.items():
        for field in ("evaluations", "judge_evaluations"):
            for i, e in enumerate(route.get(field, []) if isinstance(route, dict) else []):
                for h in (e.get("evidence_files") or {}).values():
                    for r in load(index[h], []) if h in index else []:
                        g = _body(dict(r, task=key[11:])) if isinstance(r, dict) else None
                        if g and r.get("response") and r.get("provider", e["id"]) == e["id"]:
                            prior[(key, field, i, sha(json.dumps(g, sort_keys=True).encode()))] = r["response"]
    out_dir = Path(out_dir)
    rows = [r for f in out_dir.glob("run-*.json") for r in load(f, [])]
    latest, bad = gates(rows)
    lines = ["RENEWAL PACKET -- %s -- %s" % (host, out_dir.name),
             "Gate failures (shape/identity/finish/error): %d of %d fixtures" % (len(bad), len(latest)), ""]
    decisions = {}
    review_priors = []
    for (route, field, index_, fid), r in sorted(latest.items()):
        key = (route, field, index_)
        if key not in decisions:
            decisions[key] = {"route": route, "field": field, "index": index_, "provider": r["provider"],
                              "approved": None, "rationale": "", "reviewed_fixtures": [],
                              "evidence_file": "run-%s.json" % r["provider"]}
            lines += ["", "#" * 90, "# %s  %s[%d]  %s / %s" % (route, field, index_, r["provider"], r.get("model"))]
        decisions[key]["reviewed_fixtures"].append(fid)
        review_priors.append({"route": route, "field": field, "index": index_,
            "fixture_id": fid, "record_sha256": sha(json.dumps(
                projects[route][field][index_], sort_keys=True).encode()),
            "prior": prior.get((route, field, index_, fid))})
        lines += ["--- case %s | shape=%s identity=%s finish=%s err=%s | %ss" % (
            r["case"], r.get("shape_valid"), r.get("identity_valid"), r.get("finish"), r.get("error_type"), r.get("seconds")),
            "INPUT: " + (r["user"][-400:] if len(r["user"]) < 3000 else "[%d chars] %s" % (len(r["user"]), r["user"][:300])).replace("\n", " "),
            "NEW:   " + (r.get("response") or "").replace("\n", " | "),
            "PRIOR: " + (prior.get((route, field, index_, fid)) or "(no prior answer on file)").replace("\n", " | ")[:1500], ""]
    hoa = load(out_dir / "hoa-retention.json", [])
    if hoa:
        lines += ["", "# hoa_screening (deterministic): " + ", ".join("%s passed=%s" % (x["case"], x["passed"]) for x in hoa)]
    prior_path = out_dir / "review-priors.json"
    prior_path.write_text(json.dumps(review_priors) + "\n")
    prior_path.chmod(0o600)
    (out_dir / "PACKET.txt").write_text("\n".join(lines) + "\n")
    tmpl = {"host": host, "records": sorted(decisions.values(), key=lambda d: (d["route"], d["field"], d["index"])),
            "hoa": [{"index": i, "approved": None, "rationale": ""} for i in sorted({x["index"] for x in hoa})]}
    (out_dir / "decisions.json").write_text(json.dumps(tmpl, indent=2) + "\n")
    return len(latest), len(bad)


def run_all(creds, providers, served, projects, due_before=None):
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    out_dir = EVROOT / ("renewal-%s-%s" % (stamp, "cumulus" if on_cumulus() else "cirrus"))
    out_dir.mkdir(parents=True, exist_ok=True)
    index, bodies = evidence_index()
    manifest, missing = build_manifest(projects, providers, served, index, bodies, due_before)
    mpath = out_dir / ("manifest-%s.json" % ("cumulus" if on_cumulus() else "cirrus"))
    mpath.write_text(json.dumps(manifest, indent=2) + "\n")
    log("manifest: %d cases, %d missing evidence%s" % (
        len(manifest), len(missing), "" if due_before is None else "; due approvals only"))
    procs = []
    for p in sorted({x["provider"] for x in manifest}):
        procs.append(subprocess.Popen([PY, str(Path(__file__)), "_run", str(mpath), p,
                                       str(out_dir / ("run-%s.json" % p)), "renewal-%s-%s" % (stamp, p)],
                                      cwd=str(HERE)))
    for pr in procs:
        pr.wait()
    hoa = hoa_check(out_dir, served, due_before) if on_cumulus() else []
    host = "cumulus" if on_cumulus() else "cirrus"
    fixtures, bad = write_packet(out_dir, host, projects, index)
    import approval_grace
    grace = grace_entries(out_dir, manifest)
    approval_grace.replace_source(host, grace, path=REGISTRY.with_name("approval-grace.json"))
    log("grace: %d record(s) passed every mechanical gate" % len(grace))
    # Bill's HOA screening approval may be the only one due, so its checks count too.
    return out_dir, fixtures + len(hoa), bad + sum(not r["passed"] for r in hoa), missing, len(grace)


def plan():
    """What a run WOULD do on this box -- no model calls, nothing written."""
    creds = json.loads(CREDS.read_text())
    providers = providers_here()
    projects = json.loads(REGISTRY.read_text())["projects"]
    served = served_models(creds, providers, projects)
    index, bodies = evidence_index()
    now = time.time()
    manifest, missing = build_manifest(projects, providers, served, index, bodies, now + DUE_H * 3600)
    earliest = earliest_expiry(projects, providers, served)
    by = {}
    for x in manifest:
        by[x["provider"]] = by.get(x["provider"], 0) + 1
    print(json.dumps({"host": "cumulus" if on_cumulus() else "cirrus", "served": served,
                      "records": len({(x["route"], x["field"], x["index"]) for x in manifest}),
                      "live_records": len(list(live_records(projects, providers, served))),
                      "cases": by, "missing_evidence": missing,
                      "earliest_expiry": datetime.fromtimestamp(earliest).isoformat(timespec="minutes") if earliest else None,
                      "decision_now": decide(now, earliest, load(STATE, {}) or {})}, indent=1))


def notify(text):
    try:
        from immaculate_agent import send_telegram
        return send_telegram(text)
    except Exception as ex:
        return "FAILED: %s" % type(ex).__name__


def main(force=False):
    # The bounded answer pilot shares this existing maintenance window and
    # status ledger. It generates evidence, never refreshes its own approval.
    try:
        import answer_workflow_eval
        answer_ok, answer_note = answer_workflow_eval.renewal_check()
    except Exception as exc:
        answer_ok, answer_note = False, "answer workflow check failed: " + type(exc).__name__
    if not answer_ok:
        notify(answer_note + "; review on " + ("CUMULUS" if on_cumulus() else "CIRRUS"))
    creds = json.loads(CREDS.read_text())
    providers = providers_here()
    projects = json.loads(REGISTRY.read_text())["projects"]
    served = served_models(creds, providers, projects)
    earliest = earliest_expiry(projects, providers, served)
    state = load(STATE, {}) or {}
    now = time.time()
    action = "run" if force else decide(now, earliest, state)
    if action == "remind" and not packet_covers(state.get("last_dir"), projects, providers, served, now):
        action = "run"
    host = "CUMULUS" if on_cumulus() else "CIRRUS"
    # decide() keeps using every record, so advisory ones still get fresh evidence.
    strict = strict_expiry(projects, providers, served) or earliest
    when = datetime.fromtimestamp(strict).strftime("%a %b %d %H:%M") if strict else "-"
    hours = (strict - now) / 3600 if strict else 0
    ok, note = True, ""
    completed_review = False
    if action == "none":
        note = "no live approvals for this box"
    elif action == "wait":
        note = "next renewal due by %s (%.0f h)" % (when, hours)
    elif action == "remind":
        msg = ("Approval renewal still pending on %s: packet %s is waiting for review; approvals expire %s "
               "(in %.0f h). Start a Cowork session: 'review the renewal packet'." % (host, state.get("last_dir"), when, hours))
        from capability_admission import ADVISORY_NOTE
        delivery = notify(msg + " " + ADVISORY_NOTE)
        ok = hours > 0 and delivery == "sent"
        note = ("EXPIRED; " if hours <= 0 else "") + "reminded: " + str(delivery)
    else:
        out_dir, fixtures, bad, missing, graced = run_all(
            creds, providers, served, projects, None if force else now + DUE_H * 3600)
        state.update(last_run_at=now, last_run_for=earliest, last_dir=str(out_dir))
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state, indent=2))
        expired = hours <= 0
        ok = not expired and fixtures > 0 and bad == 0 and not missing
        msg = ("%sApproval renewal tests ran on %s: %d fixtures, %d gate failure(s)%s. Review packet: %s/PACKET.txt. "
               "Approvals expire %s (%s). Start a Cowork session and say 'review the renewal packet'." % (
                   "EXPIRED -- " if expired else "", host, fixtures, bad,
                   ", %d record(s) missing evidence" % len(missing) if missing else "", out_dir, when,
                   "ALREADY EXPIRED" if expired else "in %.0f h" % hours))
        from capability_admission import ADVISORY_NOTE
        delivery = notify(msg + " " + ADVISORY_NOTE)
        ok = ok and delivery == "sent"
        completed_review = (not expired and fixtures > 0 and delivery == "sent"
                            and (not answer_ok or bool(bad or missing)))
        note = ("EXPIRED; " if expired else "") + "ran %d fixtures, %d gate failures; %d record(s) grace-eligible; packet %s; telegram %s" % (
            fixtures, bad, graced, out_dir.name, delivery)
    note = answer_note + "; " + note
    if completed_review:
        note = "completed_review; " + note
    log(note)
    return ok and answer_ok, note


def process_exit(ok, note):
    """A completed review with rejected gates is not a crashed process.

    Its ledger remains ok=False, its warning and approval gates remain active.
    Expiry, missing fixtures, failed delivery and exceptions still fail.
    """
    return 0 if ok or note.startswith('completed_review; ') else 1


# ── the install half (run after explicit review, never by the test timer) ─────
def _decisions(dirs, host):
    """Filled decisions.json from each packet dir; records keep the dir they came from."""
    recs, hoa = [], []
    for d in dirs:
        doc = load(Path(d) / "decisions.json", {}) or {}
        for r in doc.get("records", []):
            recs.append(dict(r, _dir=str(d)))
        if doc.get("host") == host:
            hoa += [dict(h, _dir=str(d)) for h in doc.get("hoa", [])]
    return recs, hoa


def install(host, mode, dirs):
    """Port of S287/S315 install_reviewed.py + install_retention.py; every guard kept.
    Cloud decisions from the CUMULUS packet apply to CIRRUS too (identical records;
    the old-record hash guard refuses if they ever diverge)."""
    assert mode in ("check", "apply")
    import capability_registry as C
    from hoa_leads import hoa_monitor as M
    path = REGISTRY; original = path.read_bytes(); before = json.loads(original); after = copy.deepcopy(before)
    recs, hoa = _decisions(dirs, host)
    here_providers = set(CLOUD) | {"vllm" if host == "cumulus" else "ollama"}
    recs = [r for r in recs if r["provider"] in here_providers]
    undecided = [r for r in recs + hoa if type(r.get("approved")) is not bool or not str(r.get("rationale", "")).strip()]
    assert not undecided, "undecided or unexplained records: %d -- review them first" % len(undecided)
    manifest = [x for d in dirs for f in Path(d).glob("manifest-*.json") for x in load(f, [])]
    changes = []
    for dec in recs:
        key, field, index = dec["route"], dec["field"], dec["index"]
        route = after["projects"][key]; old = before["projects"][key][field][index]
        assert C.contract_digest(route, HERE) == old["contract_sha256"]
        expected = [r for r in manifest if (r["route"], r["field"], r["index"]) == (key, field, index)]
        evf = Path(dec["_dir"]) / dec["evidence_file"]
        data = json.loads(evf.read_text()); chosen = []
        for fixture in expected:
            attempts = [r for r in data if (r["route"], r["field"], r["index"], r["fixture_id"]) == (key, field, index, fixture["fixture_id"])]
            assert attempts, "missing fixture"; row = attempts[-1]
            assert row["old_record_sha256"] == sha(json.dumps(old, sort_keys=True).encode()), "approval changed concurrently"
            assert row.get("shape_valid") and row.get("identity_valid") and not row.get("error_type")
            assert qualification_shape_valid(row, row.get('response')), "response violates its output contract"
            assert row["model"] == old["model"] and row["finish"] not in ("length", "max_tokens")
            assert sha(row["system"].encode()) == old["prompt_sha256"]
            h = row["health"]; assert h["healthy"] and h["model"] == old["model"] and h["location"] == old["location"]
            assert row["fixture_id"] in dec["reviewed_fixtures"]
            chosen.append(row)
        assert chosen and len(chosen) == len(dec["reviewed_fixtures"])
        at = min(r["started_at"] for r in chosen); assert time.time() - 86400 < at <= time.time()
        digest = sha(evf.read_bytes())
        rep = copy.deepcopy(old)
        rep.update(approved=dec["approved"], evaluated_at=at,
                   expires_at=(at + min(VALIDITY_S, old["expires_at"] - old["evaluated_at"])) if dec["approved"] else old["expires_at"],
                   evidence_id="RENEWAL:" + digest, evidence_files={"%s/%s" % (Path(dec["_dir"]).name, dec["evidence_file"]): digest},
                   scope=old["scope"] + " %s: identical fixture scope freshly re-evaluated; %s" % (Path(dec["_dir"]).name, dec["rationale"]))
        route[field][index] = rep
        changes.append((key, dec["provider"], dec["approved"]))
    for h in hoa:
        rows = load(Path(h["_dir"]) / "hoa-retention.json", [])
        group = [r for r in rows if r["index"] == h["index"]]
        old = before["projects"]["hoa_screening"]["evaluations"][h["index"]]
        contract = sha((M.FILTER_INSTRUCTIONS + inspect.getsource(M.screening_format) + inspect.getsource(M._screening_user)
                        + inspect.getsource(M.parse_screening)).encode())
        assert group and all(r["passed"] and r["health"]["healthy"] and r["health"]["model"] == r["model"] == old["model"]
                             and r["contract_sha256"] == old["contract_sha256"] == contract
                             and r["old_record_sha256"] == sha(json.dumps(old, sort_keys=True).encode()) for r in group)
        at = min(r["started_at"] for r in group); assert time.time() - 86400 < at <= time.time()
        if h["approved"]:
            digest = sha((Path(h["_dir"]) / "hoa-retention.json").read_bytes())
            rec = after["projects"]["hoa_screening"]["evaluations"][h["index"]]
            rec.update(evaluated_at=at, expires_at=at + VALIDITY_S, evidence_id="RENEWAL:" + digest,
                       evidence_files={"%s/hoa-retention.json" % Path(h["_dir"]).name: digest},
                       scope=rec["scope"] + " %s: HOA fixtures re-run, all decisions matched; %s" % (Path(h["_dir"]).name, h["rationale"]))
            changes.append(("hoa_screening", "vllm", True))
    # only approval/evidence/time/scope fields may change, and only on decided records
    allowed = {"approved", "evaluated_at", "expires_at", "evidence_id", "evidence_files", "scope"}
    check = copy.deepcopy(after)
    for dec in recs:
        check["projects"][dec["route"]][dec["field"]][dec["index"]] = before["projects"][dec["route"]][dec["field"]][dec["index"]]
        a, b = after["projects"][dec["route"]][dec["field"]][dec["index"]], before["projects"][dec["route"]][dec["field"]][dec["index"]]
        assert {k for k in set(a) | set(b) if a.get(k) != b.get(k)} <= allowed
    for h in hoa:
        check["projects"]["hoa_screening"]["evaluations"][h["index"]] = before["projects"]["hoa_screening"]["evaluations"][h["index"]]
    assert check == before, "a record outside the decisions would change"
    assert path.read_bytes() == original, "registry changed while preparing"
    if mode == "apply":
        snap = HERE / "config/snapshots" / ("renewal-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        snap.mkdir(parents=True, exist_ok=False)
        (snap / "registry-before.json").write_bytes(original)
        tmp = path.with_name(path.name + ".renewal.tmp")
        tmp.write_text(json.dumps(after, indent=2) + "\n"); os.chmod(tmp, path.stat().st_mode & 0o777); os.replace(tmp, path)
    print(json.dumps({"mode": mode, "host": host, "renewed": sum(1 for c in changes if c[2]),
                      "rejected": [c[0] + "/" + c[1] for c in changes if not c[2]], "unrelated_records_unchanged": True}))


def renewal_health(creds, provider):
    """Load an idle configured Ollama model before verifying renewed admission."""
    import capability_health as H
    row = H.observe(creds, provider) if provider in LOCAL else H.observe_cloud(creds, provider)
    if provider != 'ollama' or row.get('status') != 'not_resident':
        return row
    import urllib.request
    from urllib.parse import urlsplit, urlunsplit
    endpoint = urlsplit(creds['ollama_url'])
    url = urlunsplit((endpoint.scheme, endpoint.netloc, '/api/generate', '', ''))
    body = json.dumps({'model': creds['ollama_model'], 'stream': False}).encode()
    request = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(request, timeout=180) as response:
        result = json.load(response)
    if result.get('model') != creds['ollama_model'] or result.get('done') is not True:
        raise RuntimeError('renewal model load did not confirm configured identity')
    return H.observe(creds, provider)


def verify(host, dirs):
    """Port of verify_installed.py: admission code, fresh health, no inference."""
    import capability_registry as C, capability_admission as A, capability_health as H
    creds = json.loads(CREDS.read_text()); p = json.loads(REGISTRY.read_text())["projects"]
    recs, _ = _decisions(dirs, host)
    here_providers = set(CLOUD) | {"vllm" if host == "cumulus" else "ollama"}
    health, passed, held, deferred = {}, 0, 0, []
    advisory_expired = 0
    for d in [r for r in recs if r["provider"] in here_providers]:
        route = p[d["route"]]; record = route[d["field"]][d["index"]]; provider = record["id"]
        # S710: a route's own local endpoint is checked there, not on the box default
        local = C.local_endpoint_creds(route) if provider in LOCAL else {}
        key = (d["route"], provider) if local else provider
        if key not in health:
            health[key] = renewal_health(dict(creds, **local), provider)
        h = health[key]
        rows = load(Path(d["_dir"]) / d["evidence_file"], [])
        r = next(r for r in rows if (r["route"], r["field"], r["index"]) == (d["route"], d["field"], d["index"]) and r.get("response"))
        args = dict(task=record["task"], capability=record["capability"], system=r["system"],
                    contract_sha256=C.contract_digest(route, HERE))
        admitted = A.candidates([record], [h], **args)
        assert bool(admitted) == (d["approved"] and h.get("healthy", False)), (d["route"], provider, "wrong admission")
        if d["approved"] and not h.get("healthy"):
            deferred.append(d["route"]); continue
        if d["approved"]:
            expired = copy.deepcopy(record); expired["expires_at"] = time.time() - 1
            expired_admitted = bool(A.candidates([expired], [h], **args))
            assert expired_admitted == A.expiry_is_advisory(record["task"])
            advisory_expired += int(expired_admitted)
            passed += 1
        else:
            held += 1
    print(json.dumps({"host": host, "renewed_records_admitted": passed, "failed_review_records_rejected": held,
                      "expired_copies_rejected": passed - advisory_expired,
                      "advisory_expired_copies_admitted": advisory_expired, "runtime_deferred": deferred}))


# ── selftest (offline, no registry or network) ────────────────────────────────
def selftest():
    import tempfile
    ok = True

    def ck(name, cond):
        nonlocal ok
        print("  [%s] %s" % ("OK " if cond else "FAIL", name)); ok = ok and cond
    now = 1_800_000_000.0
    rec = lambda pid, model, exp, approved=True: {"id": pid, "model": model, "approved": approved, "expires_at": exp}
    projects = {
        "foundation:a": {"enabled": True, "evaluations": [rec("anthropic", "claude", now + 30 * 3600),
                                                           rec("kimi", "kimi-k3", now + 90 * 3600)]},
        "foundation:off": {"enabled": False, "evaluations": [rec("anthropic", "claude", now + 3600)]},
        "foundation:b": {"enabled": True, "evaluations": [rec("vllm", "qwen-old", now + 2 * 3600),
                                                           rec("vllm", "gpt-oss", now + 60 * 3600),
                                                           rec("kimi", "kimi-k3", now + 1, approved=False)]},
        "hoa_screening": {"enabled": True, "evaluations": [rec("vllm", "gpt-oss", now + 50 * 3600)]},
    }
    served = {"vllm": "gpt-oss"}
    live = list(live_records(projects, ("anthropic", "kimi", "vllm"), served))
    ck("live: a disabled route is not renewed", all(k != "foundation:off" for k, *_ in live))
    ck("live: a local model the slot no longer serves lapses", all(e["model"] != "qwen-old" for *_, e in live))
    ck("live: an unapproved record is not renewed", all(e["approved"] for *_, e in live))
    cut = LET_LAPSE[("foundation:business-idea-ideate", "evaluations", "anthropic")]
    idea = lambda pid, exp: {"foundation:business-idea-ideate": {"enabled": True, "evaluations": [rec(pid, "m", exp)]}}
    ck("live: S809 an approval Buddy let lapse is not tested; its requalified or sibling record is",
       [len(list(live_records(idea(p, x), ("anthropic", "kimi"), {})))
        for p, x in (("anthropic", cut - 1), ("anthropic", cut), ("kimi", cut - 1))] == [0, 1, 1])
    ck("live: CIRRUS (ollama only) owns no cloud record", not list(live_records(projects, ("ollama",), {})))
    ck("expiry: earliest live one (30 h), not the lapsing qwen (2 h)",
       earliest_expiry(projects, ("anthropic", "kimi", "vllm"), served) == now + 30 * 3600)
    # S710: a route that names its own local endpoint is served by that endpoint alone
    ep = {"vllm": {"url": "http://192.168.100.11:8000", "model": "qwen", "timeout": 1500}}
    routed = {"foundation:q": {"enabled": True, "local_endpoints": ep,
                               "judge_evaluations": [rec("vllm", "qwen", now + 40 * 3600)]},
              "foundation:g": {"enabled": True, "evaluations": [rec("vllm", "gpt-oss", now + 50 * 3600)]}}
    pv = ("anthropic", "kimi", "vllm")
    ck("live: S710 a route's own endpoint serves its record (box serves gpt-oss)",
       [(k, e["model"]) for k, _, _, e in live_records(routed, pv, {"vllm": "gpt-oss", "foundation:q/vllm": "qwen"})]
       == [("foundation:q", "qwen"), ("foundation:g", "gpt-oss")])
    ck("live: S710 an unreachable route endpoint lapses its record, never the box default",
       [k for k, *_ in live_records(routed, pv, {"vllm": "qwen", "foundation:q/vllm": None})] == [])
    import capability_health as _H
    saved_observe = _H.observe
    try:
        _H.observe = lambda c, p: {"model": c.get("vllm_model") or "gpt-oss"}
        sv = served_models({"vllm_url": "http://127.0.0.1:8000"}, pv, routed)
        ck("served: S710 the box slot and each route endpoint are observed separately",
           sv == {"vllm": "gpt-oss", "foundation:q/vllm": "qwen"})
        bad = {"foundation:q": dict(routed["foundation:q"], local_endpoints={"vllm": {"url": "ftp://x"}})}
        ck("served: S710 a malformed route endpoint is unserved (its record lapses)",
           served_models({}, pv, bad)["foundation:q/vllm"] is None)
        ck("served: S710 CIRRUS (no vllm here) observes no route endpoint",
           served_models({}, ("ollama",), routed) == {"ollama": "gpt-oss"})
    finally:
        _H.observe = saved_observe
    mixed = {"foundation:business-idea-ideate": {"enabled": True, "evaluations": [
                 {"id": "kimi", "approved": True, "expires_at": now - 99}]},
             "foundation:pedagogy-topic": {"enabled": True, "evaluations": [
                 {"id": "kimi", "approved": True, "expires_at": now + 99}]}}
    ck("strict expiry ignores an advisory record, earliest does not",
       strict_expiry(mixed, ("kimi",), {}) == now + 99 and earliest_expiry(mixed, ("kimi",), {}) == now - 99)
    ck("decide: nothing live -> none", decide(now, None, {}) == "none")
    ck("decide: not due during this packet's life -> wait", decide(now, now + 93 * 3600, {}) == "wait")
    ck("decide: within 72 h, no packet -> run", decide(now, now + 70 * 3600, {}) == "run")
    ck("decide: S809 due seconds after the 72 h mark -> run (three tries, not two)",
       decide(now, now + 72 * 3600 + 20, {}) == "run")
    with tempfile.TemporaryDirectory() as td:
        row = lambda r: {"case": "c", "system": "s", "user": r, "max_tokens": 9, "provider": "kimi", "task": r}
        p = Path(td) / "run-kimi.json"
        p.write_text(json.dumps([row("late"), row("soon"), row("gone")]))
        h = sha(p.read_bytes())
        due_rec = lambda exp: dict(rec("kimi", "kimi-k3", exp), prompt_sha256=sha(b"s"), evidence_files={"r": h})
        three = {"foundation:late": {"enabled": True, "evaluations": [due_rec(now + 93 * 3600)]},
                 "foundation:soon": {"enabled": True, "evaluations": [due_rec(now + 91 * 3600)]},
                 "foundation:gone": {"enabled": True, "evaluations": [due_rec(now - 99 * 3600)]}}
        tasks = lambda due: [x["task"] for x in build_manifest(three, ("kimi",), {}, {h: p}, {}, due)[0]]
        ck("manifest: S809 only approvals due within DUE_H, expired ones included",
           tasks(now + DUE_H * 3600) == ["soon", "gone"])
        ck("manifest: --force still tests every approval", tasks(None) == ["late", "soon", "gone"])
        ck("manifest: missing evidence is reported for due approvals only",
           [m[0] for m in build_manifest(three, ("kimi",), {}, {}, {}, now)[1]] == ["foundation:gone"] * 2)
        packet = Path(td) / "packet"; packet.mkdir()
        sh = lambda e: sha(json.dumps(e, sort_keys=True).encode())
        soon = three["foundation:soon"]["evaluations"][0]; soon["expires_at"] = now + 70 * 3600
        gone = three["foundation:gone"]["evaluations"][0]
        (packet / "manifest-cumulus.json").write_text(json.dumps([{"old_record_sha256": sh(x)} for x in (soon, gone)]))
        covers = lambda: packet_covers(packet, three, ("kimi",), {}, now)
        ck("reuse: S809 a packet holding every due approval is reused, a later one may be absent", covers())
        soon["contract_sha256"] = "repinned"
        ck("reuse: S809 a due approval repinned since the packet -> re-run", not covers())
        soon.pop("contract_sha256"); three["foundation:late"]["evaluations"][0]["expires_at"] = now + 24 * 3600
        ck("reuse: S809 an omitted approval whose date moved closer -> re-run", not covers())
        ck("reuse: S809 no packet -> re-run", not packet_covers(None, three, ("kimi",), {}, now))
    # The review (foundation_renewal_auto.run_once) calls a record due 72 h before
    # expiry while its packet is up to 20 h old: every such record must be in the packet.
    ck("due window covers any review of this packet", all(
        exp <= now + DUE_H * 3600 for age in range(0, STALE_H + 1) for exp in [now + age * 3600 + 72 * 3600]))
    ck("decide: fresh packet for the same expiry -> remind, no re-run",
       decide(now, now + 30 * 3600, {"last_run_at": now - 3600, "last_run_for": now + 30 * 3600}) == "remind")
    ck("decide: packet older than STALE_H -> run again (installer needs < 24 h)",
       decide(now, now + 30 * 3600, {"last_run_at": now - 21 * 3600, "last_run_for": now + 30 * 3600}) == "run")
    ck("decide: packet that would be stale at the next 10:00 review -> run (S613: 17.3 h)",
       decide(now, now + 30 * 3600, {"last_run_at": now - 17.3 * 3600, "last_run_for": now + 30 * 3600}) == "run")
    ck("decide: a packet for an OLD expiry does not count -> run",
       decide(now, now + 30 * 3600, {"last_run_at": now - 3600, "last_run_for": now - 99}) == "run")
    ck("decide: already expired -> run (and main marks it unhealthy)", decide(now, now - 60, {}) == "run")
    ck("body: a row without max_tokens uses the caller's real value (S313 STRATUS)",
       _body({"case": "c", "system": "s", "user": "u", "task": "stratus:monthly"})["max_tokens"] == 4000)
    ck("body: an unknown task without max_tokens is not guessed",
       _body({"case": "c", "system": "s", "user": "u", "task": "other"}) is None)
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "decisions.json").write_text(json.dumps({"host": "cumulus", "records": [
            {"route": "foundation:a", "field": "evaluations", "index": 0, "provider": "anthropic",
             "approved": None, "rationale": "", "reviewed_fixtures": ["f"], "evidence_file": "run-anthropic.json"}],
            "hoa": []}))
        recs, _ = _decisions([d], "cumulus")
        undecided = [r for r in recs if type(r.get("approved")) is not bool or not r.get("rationale", "").strip()]
        ck("install: a template left approved=null is refused (undecided)", len(undecided) == 1)
        ck("install: records remember the packet dir they came from", recs[0]["_dir"] == str(d))
    print("selftest:", "PASS" if ok else "FAIL")
    return ok


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["selftest"] or "--selftest" in a:
        sys.exit(0 if selftest() else 1)
    if a[:1] == ["_run"]:
        run_provider(a[1], a[2], a[3], a[4]); sys.exit(0)
    if a[:1] == ["install"]:
        install(a[1], a[2], a[3:]); sys.exit(0)
    if a[:1] == ["verify"]:
        verify(a[1], a[2:]); sys.exit(0)
    if a == ["--plan"]:
        plan(); sys.exit(0)
    if a and a != ["--force"]:
        sys.exit("usage: foundation_renewal.py [--force|--plan] | install HOST check|apply DIR... | verify HOST DIR... | selftest")
    # One job_status name per ledger, each in the file its box runs, so
    # job_status's static check can see which box records which name (S316):
    # this file is the CUMULUS entry point; CIRRUS runs foundation_renewal_cirrus.py.
    if not on_cumulus():
        sys.exit("on CIRRUS run foundation_renewal_cirrus.py (it records CIRRUS's own ledger name)")
    ok, note = main(force="--force" in a)
    try:
        import job_status
        job_status.record("foundationrenewalcumulus", ok, note[:300])
    except Exception as ex:
        log("job_status.record failed: %s" % ex)
    sys.exit(process_exit(ok, note))
