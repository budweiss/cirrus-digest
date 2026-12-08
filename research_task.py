#!/usr/bin/env python3
"""research_task.py — hand it requirements, walk away, get a recommendation back.

S74, 2026-08-23.

    Buddy: "I have another project I want to start tomorrow, that will require a
    lot of research. I don't want to spend hours waiting for response but give
    some requirements and have you either on cirrus or Cumulus do the research
    and come back with the best solution."

WHY THIS IS A THIN FILE
-----------------------
Almost none of this is new. CIRRUS already has every part:

    cirrus_daily.search_web          Brave -> Gemini grounding -> Claude -> DDG,
                                     each hard-deadline bounded
    cirrus_daily.fetch_article_content
    ensemble.best_answer             the 4-provider council (anthropic/gemini/
                                     grok/openai), degrading to escalate()
    deep_research.py                 the same shape, but ENTITY-scoped

What was missing is a front door for an OPEN QUESTION rather than a known
entity: "here are my requirements, find me the best option." So this composes
the existing pieces and adds only the three things that were genuinely absent —
decomposition into sub-questions, a comparison across candidates, and a written
recommendation with its reasoning exposed.

IT RUNS DETACHED. That is the point. Submit and go; the answer lands in
out/research/ and a Telegram line says it is ready. Nobody waits at a prompt.

HONESTY REQUIREMENTS, because a research tool that flatters is worse than none:
  * every claim carries its source URL, or it is marked UNSOURCED
  * the council's DISAGREEMENTS are reported, not averaged away — where the
    providers split is exactly where Buddy's judgment is needed
  * "no good option found" is a valid, first-class answer
  * what was NOT checked is stated, so absence of a caveat is never mistaken
    for absence of risk

USAGE
    research_task.py --brief briefs/my-question.md
    research_task.py --question "..." --requirement "..." --requirement "..."
    research_task.py --brief b.md --dry-run     # plan only, no searches, no spend
"""
import knowledge_freshness
import argparse
import re
import json
import os
import sys
import time
from datetime import datetime

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)
OUT_DIR = os.path.join(REPO, "out", "research")

MAX_SUBQ = 6          # decomposition width — more is rarely better, just slower
MAX_RESULTS = 4       # search results per sub-question
MAX_FETCH = 3         # pages actually fetched per sub-question


PLANNING_SUCCESS = (
    "Supported primary-source findings that answer the brief and meet all hard "
    "requirements, or an explicit statement that evidence is insufficient.")


def _creds():
    return json.load(open(os.path.join(REPO, "config", "credentials.json")))


def _council(system, user, creds, task, max_tokens=6000):
    """The existing 4-provider council. Returns (meta, text)."""
    import ensemble
    if task == 'research:decompose':
        creds = _planning_creds(creds)
    return ensemble.best_answer(system, user, creds, task=task,
                                max_tokens=max_tokens, mode="council",
                                validate=_valid_decomposition if task == "research:decompose" else None)


def decompose(question, requirements, creds):
    """Turn a brief into concrete, separately-searchable sub-questions."""
    reqs = "\n".join(f"- {r}" for r in requirements) or "(none stated)"
    sys_p = (
        (
            'You break a research brief into at most %d SEPARATELY SEARCHABLE sub-questions. Each must be '
            'answerable from public sources and must matter to the decision. Do not pad to reach the limit — '
            'fewer, sharper questions beat more vague ones. Preserve all hard constraints. A missing study or '
            'unsuccessful search means evidence is insufficient; it does not prove that no evidence exists. '
            'Frame success as supported findings or explicitly insufficient evidence, never assumed '
            'effectiveness or a definitive absence claim. Do not invent findings. Reply ONLY with JSON: '
            '{"subquestions": ["..."], "success_looks_like": "one sentence"} Output exactly the JSON object, '
            'without code fences or surrounding text. Build the plan from the brief and hard requirements. Use a '
            'distinct evidence topic for each question; closely related details that share a primary-source '
            'search may be grouped. Do not ask for the same program description, structure, eligibility, or '
            'other information again under a different question. Each question must seek source information, not '
            'ask to integrate, rank, recommend, or write the final answer; synthesis happens later. Prefer two '
            'to four questions when those cover the actual brief, and use the higher limit only for genuinely '
            'distinct necessary topics. Before returning, check that every hard requirement has a search target, '
            'then merge overlapping questions. Missing retrieval must remain insufficient evidence.\nFinal '
            'serialization pass: the entire response must parse directly as a JSON object. Start with { and end '
            'with }. Do not wrap it in Markdown or backticks. First assign a distinct missing-evidence topic to '
            'each question, then merge questions that would retrieve the same evidence. A question to compare, '
            'integrate, recommend or write the answer is not an evidence topic and must be removed. Check all '
            "hard requirements before emitting the final JSON.\nTopic ownership check: assign each program's "
            'design, structure, eligibility and participation/enrollment requirements to one question only. '
            'Eligibility and participation requirements are the same search topic; never request them again in '
            'an outcomes question. An outcomes question asks only for measured participation or outcomes, not '
            'participation requirements. Keep different programs distinct and preserve every hard constraint.'
            '\nBuild questions by the primary documents they retrieve, not by individual requirements. '
            'One deployment/data-architecture question must cover platform, offline operation, hosting and '
            'data location together; do not split offline support from cloud storage/privacy. One primary-study '
            'question must cover whether studies exist and their methods, samples and measured outcomes together; '
            'do not split study discovery, methodology and results. Cover each requirement inside its owning '
            'question. For each proposed pair, if the same primary documents would answer both, merge them '
            "before emitting JSON. Preserve the brief's audience and constraints without adding a separate "
            'question just to restate a constraint.'
        ) % MAX_SUBQ
    )
    sys_p += " Set success_looks_like to this exact application acceptance rule: " + json.dumps(PLANNING_SUCCESS)
    usr = f"BRIEF\n{question}\n\nREQUIREMENTS (hard constraints)\n{reqs}"
    _, text = _council(sys_p, usr, creds, task="research:decompose", max_tokens=1500)
    try:
        d = _parse_decomposition(text)
        return d['subquestions'], d['success_looks_like']
    except (ValueError, TypeError, KeyError):
        # No second provider call: the question itself is a safe planning fallback.
        return [question], ""


def _planning_creds(creds):
    """Request-scoped structured output; never mutates stored credentials."""
    return dict(creds, kimi_reasoning_effort='low', kimi_response_format={
        'type': 'json_schema',
        'json_schema': {'name': 'research_plan', 'strict': True, 'schema': {
            'type': 'object', 'additionalProperties': False,
            'required': ['subquestions', 'success_looks_like'],
            'properties': {
                'subquestions': {'type': 'array', 'minItems': 1, 'maxItems': MAX_SUBQ,
                                 'items': {'type': 'string', 'minLength': 1}},
                'success_looks_like': {'type': 'string', 'enum': [PLANNING_SUCCESS]}}}}})


def _parse_decomposition(text):
    t = text.strip()
    if t.startswith("```"):
        t = t.split("```")[1]
        t = t[4:] if t.lower().startswith("json") else t
    d = json.loads(t.strip())
    if (not isinstance(d, dict) or not isinstance(d.get('subquestions'), list)
        or not 1 <= len(d['subquestions']) <= MAX_SUBQ
        or any(not isinstance(x, str) or not x.strip() for x in d['subquestions'])
        or d.get('success_looks_like') != PLANNING_SUCCESS):
        raise ValueError('invalid research planning contract')
    return d


def _valid_decomposition(text):
    try:
        _parse_decomposition(text)
        return True
    except (ValueError, TypeError, KeyError, IndexError):
        return False


def gather(subq, creds):
    """search -> fetch. Returns [{url, text}] with whatever actually came back.

    S77: a sub-question that names a known primary source now OPENS IT DIRECTLY
    instead of searching around it. Two runs on 2026-08-25 reported every
    per-unit rate as UNSOURCED while the vendors publish those rates on public
    pages -- search returned blog posts *about* pricing and never the pricing.
    The registry lives in opportunity_scout.PRIMARY_SOURCES so there is one
    list, not two."""
    import cirrus_daily
    out = []
    try:
        import opportunity_scout
        low = (subq or "").lower()
        # Tokenise the KEY on any non-alphanumeric run. Splitting only on "-"
        # left "transcription/captioning" as one token containing a space, so
        # a question literally asking about transcription matched nothing.
        direct = [k for k in opportunity_scout.PRIMARY_SOURCES
                  if any(len(w) > 3 and w in low
                         for w in re.split(r"[^a-z0-9]+", k))]
        for key in direct[:2]:
            url = opportunity_scout.PRIMARY_SOURCES[key]
            body, _paywalled = cirrus_daily.fetch_article_content(url)
            if body:
                out.append(dict(knowledge_freshness.fetched_source(url, body[:6000]), paywalled=False))
                print(f"    primary source [{key}] opened directly: {url}")
    except Exception as e:
        print(f"    primary-source step skipped ({type(e).__name__}: {e})")

    try:
        urls = cirrus_daily.search_web(subq, max_results=MAX_RESULTS) or []
    except Exception as e:
        return out, f"search failed: {e}"
    for u in urls[:MAX_FETCH]:
        try:
            # fetch_article_content returns (content, IS_PAYWALLED) -- every
            # other call site in the repo names it `paywalled`. This one called
            # it `ok` and gated on it, so a clean fetch (text, False) was thrown
            # away and only PAYWALLED pages could ever become sources. Net
            # effect since S74: every run reported 0 sources and the council
            # synthesised from nothing, which reads exactly like "the web has
            # nothing on this" (2026-08-25, found on Bill's Back Creek lookup).
            body, paywalled = cirrus_daily.fetch_article_content(u)
            if body:
                out.append(dict(knowledge_freshness.fetched_source(u, body[:6000]), paywalled=bool(paywalled)))
        except Exception:
            continue
    return out, None


def render_synthesis(raw, supplied_input):
    """Fail closed on malformed provenance; render every claim with its label.

    URL membership proves provenance identity, not entailment. The independent
    quality review still judges whether each source supports the associated text.
    """
    import html
    allowed = set(re.findall(r'https?://[^\s<>\[\]()"\']+', supplied_input))
    allowed = {url.rstrip('.,;:') for url in allowed}
    def reject():
        raise ValueError('invalid research synthesis citation structure')
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                reject()
            result[key] = value
        return result
    if isinstance(raw, str):
        fenced = re.fullmatch(r'\s*```(?:json)?\s*\n(.*?)\n```\s*', raw, re.DOTALL)
        if fenced:
            raw = fenced.group(1)
    try:
        data = json.loads(raw, object_pairs_hook=pairs)
    except (TypeError, ValueError):
        reject()
    def text(value):
        if (not isinstance(value, str) or not value.strip() or len(value) > 6000
                or '\n' in value or '\r' in value or re.search(r'https?://|www\.', value)):
            reject()
        # Model text must not introduce markup, tables, or executable HTML.
        return html.escape(value.strip()).replace('\\', '\\\\').replace('|', '\\|').replace('*', '\\*').replace('_', '\\_').replace('[', '\\[').replace(']', '\\]').replace('`', '\\`')
    def claims(values):
        if not isinstance(values, list) or not 1 <= len(values) <= 40:
            reject()
        rendered = []
        for claim in values:
            if not isinstance(claim, dict) or set(claim) != {'text', 'sources'}:
                reject()
            body = text(claim['text'])
            sources = claim['sources']
            if (not isinstance(sources, list) or len(sources) > 20
                    or any(not isinstance(url, str) or url not in allowed for url in sources)):
                reject()
            label = ' '.join('<' + url + '>' for url in dict.fromkeys(sources)) if sources else 'UNSOURCED'
            rendered.append(' '.join(part + ' ' + label for part in re.split(r'(?<=[.!?])\s+', body)))
        return rendered
    keys = {'comparison', 'recommendation', 'counterargument', 'WHAT I DID NOT CHECK'}
    if not isinstance(data, dict) or set(data) != keys:
        reject()
    for section in ('recommendation', 'counterargument'):
        if not isinstance(data[section], list) or len(data[section]) != 1:
            reject()
    rows = data['comparison']
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        reject()
    out = ['## Comparison', '', '| Requirement | Option | Status | Evidence |', '|---|---|---|---|']
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'requirement', 'option', 'status', 'evidence'}:
            reject()
        if row['status'] not in ('supported', 'contradicted', 'UNCHECKED'):
            reject()
        requirement, option = text(row['requirement']), text(row['option'])
        evidence = ' '.join(claims(row['evidence']))
        out.append(f'| {requirement} | {option} | {row["status"]} | {evidence} |')
    for key, title in [('recommendation', 'Recommendation'), ('counterargument', 'Strongest argument against'), ('WHAT I DID NOT CHECK', 'WHAT I DID NOT CHECK')]:
        out.extend(['', '## ' + title, ''])
        out.extend('- ' + claim for claim in claims(data[key]))
    return '\n'.join(out) + '\n'


def synthesise(question, requirements, findings, creds):
    """Compare the options and recommend one — with disagreements preserved."""
    ev = []
    for sq, docs in findings.items():
        ev.append(f"\n### SUB-QUESTION: {sq}")
        if not docs:
            ev.append("  (nothing retrieved — treat this angle as UNCHECKED)")
        for d in docs:
            tag = " (PAYWALLED — partial text)" if d.get("paywalled") else ""
            ev.append(f"  SOURCE {d['url']}{tag}\n  {d['text'][:2500]}")
    reqs = "\n".join(f"- {r}" for r in requirements) or "(none stated)"

    sys_p = (
        (
            'You are advising someone who will ACT on this and cannot afford a flattering answer.\nRules, all '
            'mandatory:\n1. Every factual claim lists its supplied source URLs in its sources array. An empty sources array explicitly means UNSOURCED.\n2. '
            'Compare the real candidate options against the stated requirements.    Name supported failures or '
            'documented downsides. If none is documented, state the evidence gap as an uncertainty; never '
            'manufacture a flaw to fill this comparison.\n3. Recommend ONE, and give the single strongest '
            "argument AGAINST your    own recommendation.\n4. 'No good option found' is a valid answer. Say it "
            'plainly if true.\n5. End with WHAT I DID NOT CHECK — angles with no sources retrieved,    claims you '
            'could not verify. Absence of a caveat must never be    mistaken for absence of risk.\n6. Missing '
            "retrieval means UNCHECKED, never that no evidence, study, or product exists. Say 'no evidence was "
            "supplied or retrieved', not 'no evidence exists'. Never infer undocumented product features or "
            'limitations; distinguish source facts from your hypothetical risks.\nJSON only, following the transport schema below. No preamble.\nFor '
            'every requirement report a status that is exactly one of these three words: supported, contradicted, '
            'or UNCHECKED. Never use any other status wording. Describe undocumented properties as '
            'unknown. A conditional risk must remain conditional and cannot introduce an undocumented product '
            'limitation. Before returning, check each claimed feature or limitation against the supplied source '
            'sentence, including claims in the counterargument. Put unverified questions in WHAT I DID NOT '
            'CHECK.\nEvidence entailment: running offline does not by itself establish that no cloud account, '
            'cloud dependency, or third-party data transfer is required. Mark such a requirement UNCHECKED '
            'unless the supplied source explicitly establishes it. A missing mention is not proof of absence. '
            'Never call an option fully compliant when any hard requirement is UNCHECKED; a provisional '
            'preference must name the unresolved condition. Do not compare the severity of risks without '
            'supplied evidence or stated user priorities. Keep a hypothetical risk visibly conditional, and '
            'distinguish that reasoning from sourced product facts. Prefer a short grounded answer over '
            'speculative elaboration.'
            '\nFinal evidence-to-status audit (mandatory, including after long source text): for each option '
            'and each requirement, choose the source sentence first and then the status. Use supported only '
            'if that sentence establishes the entire requirement; use contradicted only if it establishes a '
            'conflict; otherwise use UNCHECKED. Silence, no mention, and compatibility with a requirement '
            'are never positive evidence. In particular, offline operation without an explicit statement '
            'about accounts, dependencies and third-party transfers leaves a no-third-party-cloud '
            'requirement UNCHECKED. A caveat admitting that a requirement is unverified must agree with its '
            'UNCHECKED status everywhere, including tables and the recommendation. Do not infer no automatic '
            'backup from a manual-backup requirement. Preserve uncertainty instead of inventing a feature or '
            'limitation. Check the final answer for these contradictions before returning it.'
            ' Keep each stated requirement separate and preserve its meaning. Distinguish instructions governing your answer from empirical claims about a candidate: audit a no-invented-evidence requirement by whether this answer invents evidence; do not merge it with whether effectiveness is established. Unknown effectiveness stays UNCHECKED in a separate entry. List the supplied URL again when repeating a sourced fact in the counterargument; keep conditional reasoning explicitly conditional.'
            '\nTransport schema (mandatory): return one JSON object, optionally enclosed in a single json code fence, with exactly these keys: comparison, recommendation, counterargument, WHAT I DID NOT CHECK. comparison is a nonempty array of objects with exactly requirement (string), option (string), status (supported, contradicted or UNCHECKED), evidence (nonempty array of claims). recommendation and counterargument are arrays of EXACTLY ONE claim each: choose one option (or explicitly no good option found) and give only the single strongest argument against it, not a list of objections. WHAT I DID NOT CHECK is a nonempty array of claims. A claim has exactly text (nonempty plain text string, no URLs or newlines) and sources (array of exact source URLs supplied in INPUT, or [] when unsourced). Do not embed citations or Markdown in text. Every item in sources must be a supplied URL; never invent one. Put no prose outside this object. The application renders this into Markdown and attaches these sources, or the literal label UNSOURCED when sources is empty, to every sentence. Empty sources explicitly labels a claim UNSOURCED, including statements about the brief, your own method, missing retrieval and answer compliance. Use a separate comparison row for each requirement and option. Keep status free of explanation and put reasoning in evidence. Preserve uncertainty; source lists do not turn an inference into a source fact. For answer instructions, such as no invented evidence, compare the answer itself, not candidate effectiveness. When evidence is absent, mark empirical requirements UNCHECKED and state no good option found rather than invent facts. WHAT I DID NOT CHECK must be the final section in the rendered report.'
            '\nBefore serializing comparison, classify every requirement as either an instruction governing this '
            'answer or an empirical property of an option. For an answer instruction, set option to This answer '
            'and audit what this answer actually does: no invented evidence is supported when this answer '
            'fabricates no evidence, even when no studies were retrieved. Give that audit its own row with '
            'sources []. Separately include a row for the effectiveness or other empirical question in the '
            'brief; if evidence is absent its status is UNCHECKED. Never use unknown effectiveness as the '
            'reason for the status of an answer-integrity instruction. Verify these two different rows exist '
            'when the brief asks an empirical question and imposes a no-invented-evidence instruction. '
            'Keep source URLs exclusively in sources arrays, never in text strings. '
            'A supported status must establish the property named in the row label itself; evidence for a '
            'different property cannot support it. If you include a documented downside as an additional '
            'comparison row, label it with the property actually documented. For example, evidence that '
            'backups must be manual supports a Manual backups row, not an Automatic backup row. A lack '
            'of documentation about automatic backups supports no conclusion about whether they exist.'
        )
    )
    usr = (f"BRIEF\n{question}\n\nREQUIREMENTS\n{reqs}\n\nEVIDENCE\n"
           + "\n".join(ev)[:90000])
    meta, text = _council(sys_p, usr, creds, task="research:synthesise",
                          max_tokens=8000)
    return meta, render_synthesis(text, usr)


def notify(msg, creds):
    try:
        import urllib.parse, urllib.request
        tok, chat = creds.get("telegram_bot_token"), creds.get("telegram_user_id")
        if not tok or not chat:
            return
        data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
        # url carries the bot token, so it must not reach argv (S73/T21)
        urllib.request.urlopen(
            urllib.request.Request(
                f"https://api.telegram.org/bot{tok}/sendMessage", data=data),
            timeout=20)
    except Exception:
        pass


def parse_brief(path):
    """A brief is markdown: prose is the question, '- ' lines are requirements."""
    q, reqs = [], []
    with open(path) as brief:
        for line in brief:
            s = line.strip()
            if s.startswith("- ") or s.startswith("* "):
                reqs.append(s[2:].strip())
            elif s and not s.startswith("#"):
                q.append(s)
    return " ".join(q), reqs


def selftest():
    """Exercise deterministic decisions without credentials, network or model calls."""
    import unittest
    suite = unittest.defaultTestLoader.loadTestsFromName('test_research_task')
    return unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--brief")
    ap.add_argument("--question")
    ap.add_argument("--requirement", action="append", default=[])
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return 0 if selftest() else 1

    if a.brief:
        question, requirements = parse_brief(a.brief)
        requirements += a.requirement
    else:
        question, requirements = a.question, a.requirement
    if not question:
        print("need --brief FILE or --question TEXT")
        return 2

    creds = _creds()
    t0 = time.time()
    print(f"brief       : {question[:100]}")
    print(f"requirements: {len(requirements)}")

    subs, success = decompose(question, requirements, creds)
    print(f"\ndecomposed into {len(subs)} sub-question(s):")
    for s in subs:
        print(f"  - {s}")
    if success:
        print(f"success looks like: {success}")

    if a.dry_run:
        print("\n== DRY RUN — no searches run, no spend ==")
        return 0

    findings, sourced = {}, 0
    for i, sq in enumerate(subs, 1):
        docs, err = gather(sq, creds)
        findings[sq] = docs
        sourced += len(docs)
        print(f"  [{i}/{len(subs)}] {len(docs)} source(s)"
              + (f"  !! {err}" if err else ""))

    meta, report = synthesise(question, requirements, findings, creds)

    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(OUT_DIR, f"research-{stamp}.md")
    with open(path, "w") as f:
        f.write(f"# Research: {question}\n\n")
        f.write(f"*{datetime.now():%Y-%m-%d %H:%M} · {len(subs)} sub-questions · "
                f"{sourced} sources · {time.time()-t0:.0f}s*\n\n")
        if requirements:
            f.write("**Requirements**\n" + "".join(f"- {r}\n" for r in requirements) + "\n")
        f.write("---\n\n" + report + "\n")
        f.write("\n---\n## Sub-questions and sources\n")
        for sq, docs in findings.items():
            f.write(f"\n**{sq}**\n")
            f.write("".join(f"- {d['url']}\n" for d in docs)
                    or "- (nothing retrieved — UNCHECKED)\n")

    print(f"\nreport: {path}   ({sourced} sources, {time.time()-t0:.0f}s)")

    # Detection, not just a number. Searches that RETURN results and then yield
    # zero sources is the signature of a broken fetch path, not a hard topic --
    # the shape that hid the paywalled/ok bug above for a month. Say so, in the
    # report and in the Telegram, so the next zero-source run is a question
    # rather than a shrug.
    warn = ""
    if subs and sourced == 0:
        warn = ("\n\n> **WARNING — 0 sources retrieved across every sub-question.** "
                "The findings below are UNGROUNDED: the council answered from its "
                "own priors, not from anything read. Searches returning results "
                "while nothing is fetched usually means the fetch path is broken, "
                "not that the topic is unfindable. Check `logs/research-task.log` "
                "for fetch errors before trusting or discarding this report.")
        with open(path, "a") as f:
            f.write(warn + "\n")
        print("  !! 0 sources across all sub-questions — report is UNGROUNDED")

    notify(f"🔎 Research done: {question[:80]}\n{sourced} sources"
           + (" — UNGROUNDED, fetch path suspect" if warn else "")
           + f"\n{os.path.basename(path)}", creds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
