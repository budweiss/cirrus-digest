"""hoa_daily_research.py — daily deep-research batch for Bill's Delaware HOA
CRM (S65, HOA-KNOWLEDGE-BASE-PLAN.md increment 2 + the hoa_monitor merge).

Replaces hoa_monitor.py's standalone weekly email with a daily batch job
that writes everything it finds into entity_kb (project hoa_leads_bill)
instead of composing its own send. entity_kb_weekly_digest.py is now the
ONLY thing that emails Bill about Delaware HOA research — this fixes the
duplicate-Monday-email problem (hoa_monitor.py used to run its own X/web/
council search AND send its own email, on the same day the new CRM digest
would also send).

Two things every run, both write-only into entity_kb, no email sent here:

1. DISCOVER — reuses hoa_leads/hoa_monitor.py's existing X+web search + the
   4-LLM council UNCHANGED (gather_x, gather_web, council_filter). Any
   community the council flags that ISN'T already in entity_kb gets added
   with a "new-discovery" signal, so it's flagged first-seen and Monday's
   digest calls it out. Anything already known gets the council's finding
   logged as a regular signal on the existing entity instead.

2. REFRESH — a rotating chunk of already-known entities, oldest
   last_updated first (self-balancing: no separate cursor to maintain,
   naturally cycles through the whole KB over weeks). Each gets a live
   deep_research.deep_research_entity() pass.

Usage:
  python3 hoa_daily_research.py [--chunk-size N] [--dry-run]
  python3 hoa_daily_research.py selftest
"""
# T34: CIRRUS runs the system python 3.9, which has no PEP 604 unions.
# This module only runs on CUMULUS today, so the `str | None` below is
# harmless there -- but a latent one is still a landmine, and it costs a
# line to disarm. S78.
from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path

import entity_kb
import hoa_lead_gate

KB_PROJECT = "hoa_leads_bill"
DEFAULT_CHUNK_SIZE = 5  # ~180 communities / 5 per day ≈ one full cycle every 36 days

# S66: a bare entity name search collides with unrelated same-named orgs
# elsewhere -- caught live: "Auburn Meadows" pulled a WA senior-living
# facility, "Barrett Farm" pulled an unrelated MA organic farm, "Breeders
# Crown" pulled the harness-racing championship instead of the Delaware
# community, "Church Creek"/"Chestnut Ridge" pulled a MD town government and
# a NY village board. Every entity here is a Kent/Sussex/New Castle County
# Delaware HOA -- ground both the search query and the extraction step in
# that, per-entity county when known.
def _hoa_query_terms(entity: dict) -> str:
    county = (entity.get("state") or {}).get("county")
    return f"{county} County Delaware HOA homeowners association" if county \
        else "Delaware HOA homeowners association"

_HOA_CONTEXT_HINT = (
    "This must be a homeowners association / residential community in "
    "Delaware. Ignore any source about a same-named entity in a different "
    "U.S. state, or about a different kind of thing entirely (a business, "
    "farm, sporting event/championship, or municipal government) that "
    "merely shares this name -- it is NOT this Delaware HOA."
)


# S66, Buddy's ask: now that current_mgmt_co/board_contact are grounded in
# real Delaware sources (not the pre-fix pollution above), a genuinely
# out-of-state management company is a real, useful signal rather than
# noise -- it's a lead for Bill: an HOA currently paying an out-of-state PM
# firm is a candidate to pitch local management to. Same detection heuristic
# used to find the pollution in the first place, now repurposed as a
# feature. Distinguishes "no data" (nothing to flag) from "flagged".
_OTHER_STATE_RX = re.compile(
    r"\b(Washington|Maryland|Virginia|New York|Massachusetts|Michigan|"
    r"Oklahoma|California|Pennsylvania|New Jersey|Ohio|Georgia|Florida|"
    r"Texas|Illinois|North Carolina|South Carolina)\b", re.IGNORECASE)
_OUT_OF_STATE_AREA_CODE_RX = re.compile(
    r"\((?!302)(\d{3})\)|(?<!\d)(?!302)(\d{3})-\d{3}-\d{4}")


def out_of_state_mgmt_reason(fields: dict) -> str | None:
    """Fields already grounded to this specific Delaware entity (post-S66 fix)
    -- if the management company's own contact info reads as based in
    another state, that's a real fact about them, not a matching error.
    Returns a short reason string, or None if nothing to flag.

    State-name matching is scoped to current_mgmt_co ONLY, not
    board_contact -- board_contact routinely lists volunteer board members'
    personal names (e.g. "Washington Alava"), and several state names
    double as common first names (Washington, Georgia, Virginia). A company
    name stating a state ("FirstService Residential Maryland Inc.") is a
    reliable signal; a person's name is not. Area-code matching (an
    unambiguous phone-number fact) still applies to both fields."""
    mgmt_co = str(fields.get("current_mgmt_co", ""))
    state_m = _OTHER_STATE_RX.search(mgmt_co)
    if state_m:
        return f"management company name references {state_m.group(1)}"
    blob = " ".join(str(fields.get(k, "")) for k in ("current_mgmt_co", "board_contact"))
    area_m = _OUT_OF_STATE_AREA_CODE_RX.search(blob)
    if area_m:
        code = area_m.group(1) or area_m.group(2)
        return f"management contact phone has a non-Delaware area code ({code})"
    return None


def flag_out_of_state_mgmt(slug: str, name: str, fields: dict, db_path: str = None) -> bool:
    """Adds an out-of-state-mgmt signal if warranted and not already present
    for this entity (avoid re-flagging the same fact every refresh cycle).
    Returns True if a new signal was added."""
    reason = out_of_state_mgmt_reason(fields)
    if not reason:
        return False
    existing = entity_kb.get_events(KB_PROJECT, slug=slug, event_type="signal", db_path=db_path)
    if any(e.get("signal_kind") == "out-of-state-mgmt" for e in existing):
        return False
    entity_kb.add_signal(
        KB_PROJECT, slug, "out-of-state-mgmt",
        f"Currently managed by an out-of-state company ({reason}) — potential "
        f"local-PM pitch opportunity.", confidence="medium", db_path=db_path)
    return True


# S67: how the daily chunk is split by confidence. The CRM went from 184 to
# 2,444 entities in one session (Sussex + New Castle ingests), which turned a
# 37-day rotation into a 16-MONTH one. Refreshing alphabetically/oldest-first
# across all of them spends the same research budget on a verified association
# and on a name we guessed off a plat record.
#
# So the chunk is allotted by confidence instead. Buddy's call, 2026-08-18:
# "verified Sussex fast, NCC slow."
#
#   high (Sussex, registered associations)  -> 3 of 5  ->  ~212-day cycle over 637
#   low  (NCC, unverified name heuristic)   -> 1 of 5  ->  slow drip over 1,623
#   unset (pre-existing ~184, incl. Kent)   -> 1 of 5  ->  ~37-day cycle, unchanged
#
# The pre-existing records keep their old cadence deliberately: those are the
# ones with real research already in them (the 2 warm / 1 watch leads live
# there), so this change must not slow down the part of the CRM that is
# actually producing.
#
# Allotments are FLOOR values, not caps. If a tier has nothing left to refresh,
# its slots spill to the others rather than going unused -- an idle slot is
# wasted budget, and a tier can legitimately run dry when everything in it was
# touched recently.
CONFIDENCE_ALLOTMENT = [("high", 3), (None, 1), ("low", 1)]


def _confidence(entity) -> str:
    return ((entity.get("state") or {}).get("lead_confidence")) or None


def pick_refresh_chunk(chunk_size: int = DEFAULT_CHUNK_SIZE, db_path: str = None) -> list:
    """Confidence-weighted rotation; least-recently-updated first WITHIN a tier.

    Still self-balancing with no persisted cursor -- whatever hasn't been
    touched longest in its tier comes up next, including entities discovery
    just added.
    """
    entities = entity_kb.list_entities(KB_PROJECT, db_path=db_path)
    entities.sort(key=lambda e: e.get("last_updated") or "")

    tiers = {}
    for e in entities:
        tiers.setdefault(_confidence(e), []).append(e)

    picked, used = [], set()
    # Scale each tier's floor to the requested chunk size so a smaller or
    # larger chunk keeps the same 3:1:1 shape rather than silently favouring
    # whichever tier is listed first.
    total = sum(n for _, n in CONFIDENCE_ALLOTMENT) or 1
    for tier, share in CONFIDENCE_ALLOTMENT:
        want = max(0, round(chunk_size * share / total))
        for e in tiers.get(tier, []):
            if len(picked) >= chunk_size or want <= 0:
                break
            if e["slug"] not in used:
                picked.append(e)
                used.add(e["slug"])
                want -= 1

    # Spill: fill any remaining slots from the global oldest-first order, so an
    # empty tier never wastes a slot.
    for e in entities:
        if len(picked) >= chunk_size:
            break
        if e["slug"] not in used:
            picked.append(e)
            used.add(e["slug"])
    return picked[:chunk_size]


def run_refresh(chunk_size: int = DEFAULT_CHUNK_SIZE, creds: dict = None,
                 dry_run: bool = False, db_path: str = None) -> dict:
    """Deep-research a rotating chunk of known entities. dry_run picks the
    same chunk but does no live search/write -- lets you see what WOULD run
    without spending anything."""
    import deep_research  # lazy: pulls in cirrus_daily/ensemble transitively

    chunk = pick_refresh_chunk(chunk_size, db_path=db_path)
    result = {"attempted": [e["name"] for e in chunk], "refreshed": 0, "found_new_info": 0,
              "out_of_state_mgmt": []}
    if dry_run or not chunk:
        return result
    for e in chunk:
        try:
            _recap, found = deep_research.deep_research_entity(
                KB_PROJECT, e["name"], e["slug"], creds,
                extra_query_terms=_hoa_query_terms(e),
                context_hint=_HOA_CONTEXT_HINT, db_path=db_path)
            result["refreshed"] += 1
            if found:
                result["found_new_info"] += 1
            after = entity_kb.get_entity(KB_PROJECT, e["slug"], db_path=db_path)
            if after and flag_out_of_state_mgmt(e["slug"], e["name"], after["state"], db_path=db_path):
                result["out_of_state_mgmt"].append(e["name"])
        except Exception:
            continue
    return result


# S537: articles the screen REJECTS were never remembered, so the same ~53 were
# fetched and re-screened every day and filled the 60-slot cap before later
# queries ran -- October found no new association. Remember rejections; an
# article screened SCREEN_LIMIT times without being kept rests SCREEN_REST_DAYS.
SCREENED_PATH = Path(__file__).resolve().parent / "data/hoa_discovery_screened.json"
SCREEN_LIMIT = 3
SCREEN_REST_DAYS = 60
GATHER_CAP = 200   # search breadth; the screen itself still gets MAX_CANDIDATES


def _load_screened(path, today):
    import json
    try:
        data = json.loads(Path(path).read_text())
    except Exception:
        return {}
    keep = {}
    for url, (count, last) in data.items():
        try:
            if (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(last, "%Y-%m-%d")).days < SCREEN_REST_DAYS:
                keep[url] = [count, last]
        except Exception:
            continue
    return keep


def _save_screened(path, data):
    import json
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=0, sort_keys=True))
    tmp.replace(path)


def _document_text(url: str) -> str:
    """Readable text of a page, for finding a solicitation's deadline. "" when
    it cannot be read, which leaves the solicitation unverified (withheld)."""
    try:
        from cirrus_daily import fetch_article_content, is_article_url
        if not is_article_url(url):
            return ""
        content, _paywalled = fetch_article_content(url)
    except Exception:
        return ""
    if hoa_lead_gate.readable_snippet(content).startswith("(no readable text"):
        return ""
    return (content or "")[:20000]


def _hoa_identity(name: str) -> str:
    """Conservative write identity: only spelling and legal HOA suffix variants.

    Keep direction, phase, numbers and all place-name words. Search ranking is
    useful for a person reading results, but must never choose a write target.
    """
    name = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()
    suffix = r"\s+(?:incorporated|inc|llc|hoa|homeowners association|home owners association|homeowners assoc|home owners assoc)$"
    while True:
        trimmed = re.sub(suffix, "", name).strip()
        if trimmed == name:
            return name
        name = trimmed


def _hoa_write_matches(name, db_path=None):
    identity = _hoa_identity(name)
    return [e for e in entity_kb.list_entities(KB_PROJECT, db_path=db_path)
            if identity and _hoa_identity(e["name"]) == identity]


def _fitted_local_screen(screen, cands, creds):
    """S707: hoa_monitor's local screen, one batch per call, each sized to fit.

    plan() admits a local call only if the prompt (date block included), the
    items and 1,024 bytes, plus 8,000 output tokens, fit the reviewed
    16,345-token capacity. Since the S650 date block (11-17) a batch of 10 or
    more full snippets does not fit, so the paid council screened on 8 nights
    from 11-24 to 12-03. A batch refused for size (NoEligibleModel: no call was
    made) shrinks. A batch that fails after a call is retried once, still local.
    A second failure still sends the whole request to the council once.
    Done here because hoa_monitor.py is pinned by the foundation:hoa-leads route.
    """
    import llm_providers as lp
    from capability_selection import NoEligibleModel
    rows, start = [], 0
    while start < len(cands):
        size, retried = min(12, len(cands) - start), False
        while True:
            try:
                part = screen(cands[start:start + size], creds)
                break
            except lp.AccountingError:
                raise
            except lp.ProviderError as exc:
                if isinstance(exc.__cause__, NoEligibleModel) and size > 1:
                    size -= 1
                    continue
                print(f"[screen] local batch of {size} failed: {exc}")
                if retried:
                    raise
                retried = True
        if part is None:
            return None
        rows.extend(dict(r, idx=r["idx"] + start) for r in part)
        start += size
    return rows


def run_discovery(creds: dict = None, dry_run: bool = False, db_path: str = None,
                  screened_path=None, today: str = None) -> dict:
    """Search for community mentions via hoa_monitor's existing gather+
    council pipeline (unchanged); anything new goes into entity_kb flagged
    first-seen, anything already known gets logged as a regular signal.
    dry_run runs the real search/council (so you see genuine candidates)
    but writes nothing to entity_kb."""
    sys.path.insert(0, str(Path(__file__).parent / "hoa_leads"))
    import hoa_monitor  # lazy: transitively needs cirrus_daily/requests

    today = today or datetime.now().strftime("%Y-%m-%d")
    screened_path = screened_path or SCREENED_PATH
    screen_cap = hoa_monitor.MAX_CANDIDATES
    hoa_monitor.MAX_CANDIDATES = GATHER_CAP   # read by gather_web at call time
    try:
        cands = hoa_monitor.gather_x() + hoa_monitor.gather_web()
    finally:
        hoa_monitor.MAX_CANDIDATES = screen_cap
    # S635: raw PDF bytes reached the screen as a "snippet" and came back as a
    # "garbled binary" finding. Done here, not in hoa_monitor.py: that file is
    # pinned by the reviewed foundation:hoa-leads route (contract_drift).
    for c in cands:
        c["text"] = hoa_lead_gate.readable_snippet(c.get("text")) or c.get("text", "")
    seen = hoa_monitor.load_seen()
    screened = _load_screened(screened_path, today)
    fresh = [c for c in cands if c["url"] not in seen
             and screened.get(c["url"], [0])[0] < SCREEN_LIMIT]
    batch = fresh[:screen_cap]
    local_screen = hoa_monitor._qualified_local_screen   # read by council_filter at call time
    hoa_monitor._qualified_local_screen = lambda c, cr: _fitted_local_screen(local_screen, c, cr)
    try:
        leads = hoa_monitor.council_filter(batch, creds) if batch else []
    finally:
        hoa_monitor._qualified_local_screen = local_screen
    council_kept = len(leads)

    # S635: the screen's judgement is not the last word. It called two state
    # snow-removal documents (an award notice and a 2014 RFP) an HOA "RFP",
    # once while admitting the PDF was "garbled binary", and Bill asked about
    # it as a live bid. Same rules the Monday digest applies (hoa_lead_gate).
    gated, withheld = [], []
    for lead in leads:
        lead["resolved_url"] = hoa_monitor._resolve_url(lead.get("url"))
        if ("doc_text" not in lead
                and hoa_lead_gate.is_solicitation(lead.get("type", ""), lead.get("why", ""))
                and not hoa_lead_gate.agency_procurement_reason(lead["resolved_url"],
                                                                lead.get("community", ""))):
            lead["doc_text"] = _document_text(lead["resolved_url"])   # for its deadline
        reason = hoa_lead_gate.withhold_reason(
            lead["resolved_url"], lead.get("community", ""), lead.get("type", ""),
            lead.get("why", ""), lead.get("doc_text", ""), today)
        if reason:
            withheld.append({"community": lead.get("community", ""),
                             "url": lead["resolved_url"], "reason": reason})
            continue
        if hoa_lead_gate.is_solicitation(lead.get("type", ""), lead.get("why", "")):
            # Open, or it would have been withheld. Say until when, so the
            # digest can re-check it on Monday and a lapsed one drops out.
            _status, detail = hoa_lead_gate.solicitation_status(
                lead["resolved_url"], lead.get("why", "") + " " + lead.get("doc_text", ""), today)
            lead["why"] = f"{lead.get('why', '').strip().rstrip('.')}. Open solicitation, {detail}."
        gated.append(lead)
    leads = gated

    result = {"candidates": len(cands), "fresh_candidates": len(fresh),
               "council_kept": council_kept, "withheld": withheld,
               "new_entities": [], "updated_entities": [],
               "resting_articles": sum(1 for c in cands if screened.get(c["url"], [0])[0] >= SCREEN_LIMIT)}
    if not dry_run and batch:
        kept = {l.get("url") for l in leads}
        for c in batch:
            if c["url"] not in kept:
                screened[c["url"]] = [screened.get(c["url"], [0])[0] + 1, today]
        _save_screened(screened_path, screened)

    newly_seen = set()
    result["repeat_articles"] = 0
    for lead in leads:
        name = (lead.get("community") or "").strip()
        if not name:
            continue
        matches = _hoa_write_matches(name, db_path=db_path)
        slug_candidate = entity_kb.slugify(name)
        collision = not matches and entity_kb.get_entity(KB_PROJECT, slug_candidate, db_path=db_path)
        if len(matches) > 1 or collision:
            result["withheld"].append({"community": name, "url": lead["resolved_url"],
                                      "reason": "ambiguous HOA identity or occupied slug"})
            continue
        is_new = len(matches) == 0
        slug = matches[0]["slug"] if matches else entity_kb.slugify(name)

        # S537: `seen` holds the search's redirect link, which is new on every
        # run, so one August WBOC article was re-logged as a finding almost
        # daily and filled Bill's Monday digest for weeks. Compare the REAL
        # article URL against what this community already has on record.
        if not is_new:
            resolved_url = lead["resolved_url"]
            known = {e.get("source_url") for e in
                     entity_kb.get_events(KB_PROJECT, slug, db_path=db_path)}
            if resolved_url in known:
                result["repeat_articles"] += 1
                newly_seen.add(lead["url"])
                continue

        if is_new:
            result["new_entities"].append(name)
        else:
            result["updated_entities"].append(name)

        if not dry_run:
            # Resolve search-redirect links (Gemini grounding, etc.) to the real
            # destination URL before storing -- same reason hoa_monitor.py's own
            # main() does this before composing Bill's email: an opaque
            # vertexaisearch.cloud.google.com redirect link is useless to a
            # human reader and the redirect can expire.
            resolved_url = lead["resolved_url"]
            # S635: a word-overlap match must not rename the record it matched.
            # "State of Delaware (GSS)" matched "Delaware State Housing
            # Authority" and overwrote its name, filing GSS papers under DSHA.
            entity_kb.upsert_entity(KB_PROJECT, slug, matches[0]["name"] if matches else name,
                                    entity_type="hoa", db_path=db_path)
            if is_new:
                summary = (f"First seen {datetime.now():%Y-%m-%d} via automated search — "
                           f"not previously in our records. {lead.get('why', '')}").strip()
                entity_kb.add_signal(KB_PROJECT, slug, "new-discovery", summary,
                                     source_url=resolved_url, confidence="medium",
                                     db_path=db_path)
            else:
                entity_kb.add_signal(KB_PROJECT, slug, lead.get("type", "other"),
                                     lead.get("why", ""), source_url=resolved_url,
                                     confidence="medium", db_path=db_path)
            newly_seen.add(lead["url"])

    if not dry_run and newly_seen:
        seen |= newly_seen
        hoa_monitor.save_seen(seen)

    return result


def run(chunk_size: int = DEFAULT_CHUNK_SIZE, dry_run: bool = False, db_path: str = None) -> dict:
    import json
    from pathlib import Path as _Path

    creds_path = _Path.home() / "projects/cirrus-digest/config/credentials.json"
    try:
        creds = json.loads(creds_path.read_text())
    except Exception as e:
        return {"ok": False, "reason": f"no creds: {e}"}

    # S77 (Buddy): the county's PUBLIC association directory is now part of the
    # DAILY run, not a one-off pull, so a board turnover or a newly registered
    # association reaches the CRM without anyone remembering to re-run it. It
    # goes FIRST: discovery and refresh below should see the contacts this adds.
    # Non-fatal by design -- if the county site is down, the rest of the day's
    # research must still happen.
    directory = {"ok": False, "reason": "not run"}
    try:
        import nccde_directory
        recs = nccde_directory.parse(nccde_directory.fetch())
        if not recs:
            raise RuntimeError("county directory returned 0 rows")
        imported = nccde_directory.import_new(KB_PROJECT, recs, apply=not dry_run)
        nccde_directory.enrich(KB_PROJECT, recs, apply=not dry_run)
        directory = {"ok": True, "rows": len(recs),
                     "imported": imported.get("created", 0)}
    except Exception as e:
        directory = {"ok": False, "reason": f"{type(e).__name__}: {e}"}
        print(f"[warn] county directory step failed (continuing): {e}")

    discovery = run_discovery(creds, dry_run=dry_run, db_path=db_path)
    refresh = run_refresh(chunk_size, creds, dry_run=dry_run, db_path=db_path)
    return {"ok": True, "dry_run": dry_run, "directory": directory,
            "discovery": discovery, "refresh": refresh}


def build_note(outcome):
    """The ledger note for one run. SELF-CONTAINED on purpose.

    S150. This was an inline f-string inside job_status.record(), so the only
    note anyone could inspect was whichever one the job happened to write last.
    Its rare paths -- a failed county directory above all -- were unreachable
    from any test, and a failure path is exactly where a rule most needs to be
    right: DIRECTORY FAILED is the one line meaning the source is genuinely down.

    Takes no imports and no module state, so runner/rule_note_lint.py can
    extract and exec this one function WITHOUT importing the module (which pulls
    in deep_research, entity_kb and the council). Same trick quiet_note_lint uses.
    """
    d = outcome.get("discovery", {}) or {}
    rf = outcome.get("refresh", {}) or {}
    dirinfo = outcome.get("directory", {}) or {}
    note = (f"{len(d.get('new_entities', []))} new, "
            f"{len(d.get('updated_entities', []))} updated, "
            f"{rf.get('refreshed', 0)} refreshed, "
            f"{rf.get('found_new_info', 0)} found_new_info")
    # Sweep evidence, so "0 new" is READABLE -- it separates "discovery found
    # nothing" from "discovery found 58 fresh and the council kept none".
    # Deliberately NOT in the rule's produced_patterns: the Rule SUMS its
    # matches, so counting candidates would make "0 kept of 58 swept" read as
    # productive and delete the check (the halftimecatalogue lesson).
    note += (f", swept {d.get('fresh_candidates', 0)} fresh of "
             f"{d.get('candidates', 0)} candidates, council kept "
             f"{d.get('council_kept', 0)}")
    # A failed directory step must not hide inside an otherwise green line -- it
    # is the only part that reaches the client with a NAME on it.
    if dirinfo.get("ok"):
        note += f", directory {dirinfo.get('rows', 0)} rows"
    else:
        note += f", DIRECTORY FAILED: {str(dirinfo.get('reason', '?'))[:60]}"
    return note


def note_samples():
    """Every note shape this job can write, and how its rule must read each.

    S150. The T93 lint only ever sees the note a job wrote TODAY, so a shape
    that appears on a rare path goes unchecked until that path runs -- and the
    failure path is when the rule matters most. These are built by CALLING
    build_note() with real outcome dicts, not by retyping strings: a retyped
    sample agrees with whatever its author believed, which is the mistake S81
    recorded and the one this work keeps re-learning.

    Self-contained, like build_note. Returns (label, note, expect) where expect
    is "productive" | "zero" | "blind".
    """
    healthy = {"directory": {"ok": True, "rows": 224},
               "discovery": {"candidates": 65, "fresh_candidates": 58,
                             "council_kept": 0, "new_entities": [],
                             "updated_entities": []},
               "refresh": {"refreshed": 5, "found_new_info": 1}}
    quiet = {**healthy, "refresh": {"refreshed": 5, "found_new_info": 0}}
    found = {**healthy,
             "discovery": {**healthy["discovery"], "new_entities": ["a", "b"]}}
    broken = {**quiet,
              "directory": {"ok": False, "reason": "HTTPError: 403 Forbidden"}}
    return [
        ("a refresh that found new info", build_note(healthy), "productive"),
        ("newly discovered entities", build_note(found), "productive"),
        ("a genuinely quiet night", build_note(quiet), "zero"),
        # THE RARE PATH: never in the ledger on a healthy week, and the only
        # shape that means the county source is actually down.
        ("the county directory failed", build_note(broken), "blind"),
    ]


def selftest() -> bool:
    """Offline-testable part only: pick_refresh_chunk's rotation logic. The
    discover/refresh live pipelines need network + API keys, same reasoning
    as deep_research.py/task_solver.py -- verified live after deploy."""
    import os
    import tempfile

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.unlink(db_path)
    checks = []
    try:
        entity_kb.upsert_entity(KB_PROJECT, "old-one", "Old One HOA", db_path=db_path,
                                occurred_at="2020-01-01 00:00:00")
        entity_kb.upsert_entity(KB_PROJECT, "new-one", "New One HOA", db_path=db_path,
                                occurred_at="2026-08-01 00:00:00")
        entity_kb.upsert_entity(KB_PROJECT, "middle-one", "Middle One HOA", db_path=db_path,
                                occurred_at="2023-01-01 00:00:00")

        chunk = pick_refresh_chunk(chunk_size=2, db_path=db_path)
        checks.append(("chunk picks the 2 least-recently-updated entities",
                       [e["slug"] for e in chunk] == ["old-one", "middle-one"]))

        full_chunk = pick_refresh_chunk(chunk_size=10, db_path=db_path)
        checks.append(("chunk size larger than the KB just returns everything",
                       len(full_chunk) == 3))

        empty_chunk = pick_refresh_chunk(chunk_size=0, db_path=db_path)
        checks.append(("chunk size 0 returns nothing", empty_chunk == []))

        checks.append(("out-of-state company name is flagged", bool(
            out_of_state_mgmt_reason({"current_mgmt_co": "FirstService Residential Maryland Inc."}))))
        checks.append(("out-of-state area code is flagged", bool(
            out_of_state_mgmt_reason({"board_contact": "Phone: (405) 348-1436"}))))
        checks.append(("a real Delaware area code (302) is NOT flagged", not
                       out_of_state_mgmt_reason({"board_contact": "Phone: (302) 555-1234"})))
        checks.append(("empty fields are NOT flagged", not
                       out_of_state_mgmt_reason({"current_mgmt_co": "", "board_contact": ""})))
        # S66 regression: caught live in the first backfill run -- a board
        # member literally named "Washington Alava" (real Woodside, DE HOA)
        # was mis-flagged before state-name matching was scoped to
        # current_mgmt_co only.
        checks.append(("a board member's name containing a state word is NOT flagged", not
                       out_of_state_mgmt_reason({"board_contact": "WASHINGTON ALAVA — Board "
                                                 "member, WOODSIDE DE"})))

        entity_kb.upsert_entity(KB_PROJECT, "oos-test", "OOS Test HOA", db_path=db_path)
        first = flag_out_of_state_mgmt("oos-test", "OOS Test HOA",
                                       {"board_contact": "(405) 348-1436"}, db_path=db_path)
        second = flag_out_of_state_mgmt("oos-test", "OOS Test HOA",
                                        {"board_contact": "(405) 348-1436"}, db_path=db_path)
        checks.append(("first out-of-state flag on an entity adds a signal", first is True))
        checks.append(("re-flagging the same entity is a no-op, not a duplicate signal",
                       second is False))

        # S537: a known article behind a NEW redirect link is not a new finding.
        import types
        article = "https://www.wboc.com/news/milford-repair-fees"
        fake = types.SimpleNamespace(
            MAX_CANDIDATES=20, gather_x=lambda: [],
            gather_web=lambda: [{"url": "https://redirect.example/token-2"}],
            load_seen=lambda: {"https://redirect.example/token-1"},
            council_filter=lambda c, creds: [{"url": c[0]["url"], "community": "Hearthstone Manor",
                                              "type": "distress", "why": "Balcony fees"}],
            _resolve_url=lambda u: article, save_seen=lambda s: None,
            _qualified_local_screen=lambda c, creds: None)
        saved = sys.modules.get("hoa_monitor")
        sys.modules["hoa_monitor"] = fake
        try:
            entity_kb.upsert_entity(KB_PROJECT, "hearthstone-manor", "Hearthstone Manor", db_path=db_path)
            entity_kb.add_signal(KB_PROJECT, "hearthstone-manor", "distress", "Balcony fees",
                                 source_url=article, db_path=db_path)
            before = len(entity_kb.get_events(KB_PROJECT, "hearthstone-manor", db_path=db_path))
            live_before = SCREENED_PATH.stat().st_mtime if SCREENED_PATH.exists() else None
            tmp_screened = Path(tempfile.mkdtemp()) / "screened.json"
            res = run_discovery({}, db_path=db_path, screened_path=tmp_screened)
            after = len(entity_kb.get_events(KB_PROJECT, "hearthstone-manor", db_path=db_path))
            checks.append(("a known article under a new redirect link is not re-logged",
                           after == before and res["repeat_articles"] == 1))
            fake._resolve_url = lambda u: article + "-new"
            run_discovery({}, db_path=db_path, screened_path=tmp_screened)
            checks.append(("a genuinely new article for a known HOA is still logged",
                           len(entity_kb.get_events(KB_PROJECT, "hearthstone-manor",
                                                    db_path=db_path)) == before + 1))
            # S537: rejected articles rest; the screen never gets more than its cap.
            batches = []
            many = [{"url": f"https://news.example/{i}"} for i in range(70)]
            fake.gather_web = lambda: many[:fake.MAX_CANDIDATES]
            fake.load_seen = lambda: set()
            fake.council_filter = lambda c, creds: batches.append(list(c)) or []
            fake.MAX_CANDIDATES = 60
            screened_file = Path(tempfile.mkdtemp()) / "screened.json"
            for day in ("2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"):
                res = run_discovery({}, db_path=db_path, screened_path=screened_file, today=day)
            checks.append(("search reaches past the screen cap but the screen gets at most 60",
                           len(batches[0]) == 60 and res["candidates"] == 70))
            checks.append(("the screen cap is restored after the search", fake.MAX_CANDIDATES == 60))
            # S707: the screen sees the size-fitting local wrapper; it is restored after.
            unwrapped, during = fake._qualified_local_screen, []
            fake.council_filter = lambda c, creds: during.append(fake._qualified_local_screen) or []
            run_discovery({}, dry_run=True, db_path=db_path, screened_path=screened_file, today="2026-11-05")
            checks.append(("the screen uses the fitted local screen, restored afterwards",
                           during and during[0] is not unwrapped
                           and fake._qualified_local_screen is unwrapped))
            checks.append(("an article rejected 3 times rests, letting new ones in",
                           [b[0]["url"] for b in batches[:4]] == ["https://news.example/0"] * 3
                           + ["https://news.example/60"] and res["resting_articles"] == 60))
            later = run_discovery({}, db_path=db_path, screened_path=screened_file, today="2027-01-05")
            checks.append(("a rested article is screened again after 60 days", later["resting_articles"] == 0))
            dry_file = Path(tempfile.mkdtemp()) / "dry.json"
            run_discovery({}, dry_run=True, db_path=db_path, screened_path=dry_file)
            checks.append(("a dry run records nothing", not dry_file.exists()))
            live_after = SCREENED_PATH.stat().st_mtime if SCREENED_PATH.exists() else None
            checks.append(("the selftest never touches the live screened file (T32)", live_before == live_after))
        finally:
            if saved is not None:
                sys.modules["hoa_monitor"] = saved
            else:
                sys.modules.pop("hoa_monitor", None)
    finally:
        if os.path.exists(db_path):
            os.unlink(db_path)

    all_ok = all(ok for _, ok in checks)
    for desc, ok in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {desc}")
    return all_ok


if __name__ == "__main__":
    import argparse

    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        sys.exit(0 if selftest() else 1)

    parser = argparse.ArgumentParser()
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    outcome = run(chunk_size=args.chunk_size, dry_run=args.dry_run)
    print(outcome)

    # S69: this module NEVER recorded to job_status. The S65 merge pointed the
    # cirrus-hoaleads service here, but the job_status.record call stayed behind
    # in hoa_leads/hoa_monitor.py -- so the ledger's last hoaleads entry was
    # 2026-08-10 while the job ran daily. The morning brief's overdue check
    # eventually fired (cadence 192h) and that is how it surfaced.
    #
    # Note the completeness check could NOT have caught this: it keys on the
    # run epoch, so a job that stops recording looks like one already-counted
    # run forever. Overdue-detection and completeness-detection are genuinely
    # complementary -- this needed the former.
    if not args.dry_run:
        try:
            import job_status
            job_status.record("hoaleads", bool(outcome.get("ok")),
                              build_note(outcome))
        except Exception as e:
            print(f"job_status.record failed: {e}")
    sys.exit(0 if outcome.get("ok") else 1)
