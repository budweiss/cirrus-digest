# Follow-up research with a bounded evidence trail

`research_deep.py` is an optional, hand-run public-research entry point. It uses
`research_task.decompose` and `research_task.synthesise`, with their existing
reviewed prompts, model identities, admission gates and output renderer. It
adds no schedule and sends no mail or Telegram messages.

## What it does

1. Plan up to three source questions for the original brief.
2. Search and fetch public pages, then produce a cited assessment.
3. Feed unresolved requirements and unchecked angles back into the planner,
   along with earlier queries so it can choose narrower follow-up questions.
4. Repeat until requirements are assessed, queries repeat, two rounds add no
   new evidence, a call fails, context/budget limits are reached, or ten rounds
   are complete.

Ten rounds is a maximum, not ten levels of exponential branching. Each round
has at most three queries and each query supplies at most two source excerpts.
Duplicate URLs are retained once; identical text on another URL does not count
as progress. Every round saves its questions, target gaps, source URLs, report,
remaining unknowns and costs. The final report explains the research trail.

A resolved requirement may be contradicted: a supported negative answer is a
valid outcome. Missing retrieval never establishes that no answer exists.
Repeated queries or no new evidence mean this investigation exhausted its
current leads, not that all possible research is exhausted. Fetched pages use
bounded excerpts, which are explicitly disclosed. Stored cookies are not used;
non-public addresses and credential-bearing URLs are refused, including on
redirects. Only explicitly public, non-sensitive briefs belong in this mode.
Private, financial, holdings and private-report work must use owned-machine
local-only workflows instead.

## Budget and continuation

Default: **10 rounds and $50 total**. Smaller dollar and round limits are
supported. The existing LLM ledger enforces one stable session budget. The
maximum allowed Brave search cost is reserved before assigning the model
budget, using the existing wrapper's $0.005/search accounting estimate. This
mode uses Brave directly, without the unbudgeted paid search-fallback chain.
The report labels the combined model/search figure as estimated spend.

At round ten the program stops. If the last round added evidence, recent rounds resolved a cited evidence
gap, and unresolved leads remain, it writes a continuation request with those leads, why they
are promising and the remaining budget. It never automatically starts round
eleven. Explicitly approving an extension preserves the session ID, ledger,
previous spend, source history and earlier questions. It must run on the same
host and ledger; an extension cannot silently reset the dollar cap.

## Usage on CUMULUS1

Create a public brief with the question as prose and each hard requirement on
a `- ` line. Use a genuinely public input; do not place private information in a
file just because the flag is named public.

```sh
cd ~/cirrus-digest
.venv/bin/python research_deep.py --public-brief /path/to/public-brief.md --dry-run
.venv/bin/python research_deep.py --public-brief /path/to/public-brief.md --rounds 10 --max-usd 50
```

Dry run validates the request without credentials, network access or model
calls. A live run prints its checkpoint/report paths and final disposition.
Reports and checkpoints default to `out/research-deep/<session>/`, mode 0600.
If a later round fails, the report explicitly identifies the last round whose
evidence it actually assessed. Source and question details are kept in the
checkpoint, rather than being printed to a general log.

After Buddy approves continuing the specific investigation:

```sh
.venv/bin/python research_deep.py --resume out/research-deep/<session>/state.json --more-rounds 5
```

An extension accepts one to ten additional rounds, only from a run stopped at
its round limit. It does not renew model routes or bypass lapsed approvals.
There is no automatic notification delivery: when operating it from chat,
read the resulting continuation request and bring it back to Buddy.

## Planning context and failures

Follow-up context is fitted to the live planning route's existing cost and
context limits. The full original question and hard requirements are retained;
the next call receives only the unresolved points that fit, while the complete
history remains in the checkpoint. An original brief that cannot fit is refused
rather than silently dropping a requirement or raising the route budget. Public
page fetches also have a thirty-second wall deadline.

The initial live two-round test exposed this per-call planning-budget limit.
Its failed receipt was retained, and the compact follow-up path was tested
against the real reviewed route before deployment.

## First public investigation repairs (S714)

The offline knowledge-base investigation exposed opening-only excerpts that missed
relevant sections of long pages, and high-effort synthesis exhausting 8,000 output
tokens. Source excerpts now select a contiguous passage matching the query,
retaining the 1,000-byte bound without inventing a summary. Reports compare at
most two approaches at a time while preserving every hard requirement and placing
remaining alternatives among follow-up gaps.

Deeper synthesis requests 16,000 output tokens and a 300-second connection timeout.
The existing reviewed model, system prompt, capacity/cost admission, $1 synthesis
call gate and rejection of truncated output remain unchanged. Failed attempts are
retained and billed calls remain in the same session ledger. A known timed-out
request's conservative cost reserve can be retained in the checkpoint as
`uncertain_cost_reserve_usd`; it is subtracted before assigning the model budget.
The displayed ledger estimate does not include this separately labelled reserve.

The live investigation completed eight assessments, then round nine retrieved no
new sources and unnecessarily resynthesized the same evidence, hitting the output
limit. Empty follow-up rounds now reuse the previous assessment and preserve its
original evidence-round label. Exhausted search allowance stops before another
paid planning call. A deterministic replay of that exact saved final round makes
zero synthesis calls and stops at the 30-search allowance; it does not relabel the
original live failure as a successful live stopping decision.

A subsequent fresh live run (same public brief, aggregate budget carried forward)
exhausted the 16,000-token allowance on a round with new evidence. The current
request now allows 32,000 output tokens and a 600-second connection timeout.
These are request ceilings, not spending permission: the unchanged reviewed
capacity checks and $1 per-call synthesis gate must still admit the estimated
request, and truncated output is still rejected. The 16,000-token run remains
recorded as a failure; a new full live run is required to validate the change.

The next live run completed three assessments, then the unchanged citation renderer
rejected round four. Deeper synthesis now retains raw response receipts in the
public-only checkpoint and allows one correction call for that specific validation
error, with at most two such corrections in the whole investigation. The retry
uses the same ledger and admission gates and must pass the same renderer; invalid
output is never substituted for a report. Other failures still stop the run.

The next fresh run completed nine assessments before the tenth planner response
failed the unchanged planning validator. Planning now retains public raw response
receipts and permits one correction per round, at most two per investigation,
only after an actually received invalid planning response. Admission or transport
failures without such a response do not retry. The correction preserves the
original requirements, fits the existing input/cost allowance, and must pass the
same validator. All failed runs remain charged against the original $50 cap.

## Source support is checked before publication (S714)

The public recursive CLI now checks every comparison evidence claim and sourced
prose claim after the unchanged draft-format validation and before publishing the
assessment or using it for progress, follow-ups or stopping. `research_support.py`
uses an independent local Qwen3.8-27B-FP8 reviewer on CUMULUS2, orchestrated from
CUMULUS1; this is separate from Claude drafting. It verifies complete claim meaning,
entity/version/qualifiers, each cited excerpt, and the row requirement/status.
Official/primary-document requests reject secondary summaries as support. Every
passing claim requires an exact supporting witness from every cited source,
mechanically matched to the actual excerpt supplied to the drafter. Witness presence
alone is insufficient: the semantic reviewer must also pass. Only checked rows
can remain supported or contradicted; UNCHECKED rows are never promoted by the gate.

Rejected factual text is removed from the displayed assessment, its row becomes
UNCHECKED, and a specific evidence follow-up is added. Any rejected comparison row
withholds the recommendation. Missing text, malformed checks, wrong model identity,
truncation, unavailable reviewer, or ambiguity all withhold support. Drafts and
per-claim verdicts/witnesses remain in the public checkpoint for audit. Exact-input
checks are cached with source text, claim, requirement/status, policy hash and model;
changed inputs are checked again. No cloud fallback, new paid reviewer, service or
schedule is introduced. Source checks are confined to the opt-in recursive workflow;
existing reviewed foundation contracts and approval gates are unchanged.

An independent model is still fallible. Qualification includes true positives and
adversarial false claims, including PostgreSQL, backup automation overreach,
wrong-entity citations, missing compound-claim details, irrelevant sources, missing
information misread as contradiction, secondary evidence and source prompt injection.
The exact prior live failure is also checked before a new live investigation. These
controls improve measured source fidelity; they are not a guarantee of truth outside
the evidence or a substitute for installation/performance/recovery tests.

Real-packet qualification exposed stitched quotations (ellipses) that failed exact
matching. The reviewer now selects only pre-extracted source passages through a
constrained enum, with multiple passages allowed per source and exact membership
still enforced. A separate property verdict checks the row conclusion itself, in
addition to its evidence sentences. Thus a true sentence about manual backups
cannot qualify an automatic-backup requirement. Review errors retain public-only
response receipts for diagnosis and never silently become supported facts.

A fresh live run exposed a source-authority miss: an accurate-looking access-control
row passed using Wikipedia and a comparison blog despite the official-documentation
constraint. That run was stopped and retained with all charges. Source authorship
is now a separate first decision, on fresh context before entailment: each page must
be classified as primary documentation for the named subject, not merely credible
or factually plausible. Secondary/unknown pages cannot proceed to a supported claim
when primary sources are required. Authority decisions are retained separately.
Witness choices are also bound to their own source URL to prevent cross-source
quotation mismatches. Model self-approval rows labelled This answer are omitted:
they are neither product facts nor sensible public research targets. The gate never
uses a model's self-certification as evidence that the answer is accurate.

Each check receives the original question and requirements, so a short table label
cannot drop an offline or other hard constraint. Explicit conjunctions and lists
also receive individual component checks; all must pass before the whole row can
be supported. The semantic reviewer never sees the author's proposed row status:
it classifies a neutral hypothesis as entailed, contradicted, or insufficient.
Code compares that independent relationship with the proposed status afterward.
Unconfirmed offline editing therefore remains unresolved, rather than becoming
an unsupported negative finding. Evidence passages are required separately for
every cited URL on a substantive decision, and still undergo exact-text checks.

If a draft cites a URL that was not retrieved (including a trailing-slash mismatch),
the recursive caller withholds that entire claim, clears its citations, and leaves
the comparison row unchecked. It never guesses an equivalent URL. The unchanged
renderer must accept the remaining structure, then independent source checking
still runs. Original and derived receipts record exactly which claims were withheld.
Other malformed structure remains rejected under the bounded format-repair path.

A conservative witness-context safeguard also withholds conclusions whose selected
passages overlap or follow a planned/proposed/future-feature marker or roadmap in
a flattened excerpt. This prevents a plausible semantic vote from promoting a
roadmap item into a current capability. Earlier current-feature passages remain
eligible. Safeguard interventions retain the original vote for audit.

A further fresh witness-only review now checks each cited source's selected passages
against the neutral hypothesis without seeing the first vote or reasoning. All must
establish the expected relationship. This closes a live error where an irrelevant
AI-answer quotation passed a licensing/hosting inference: licensed does not mean
cloud-only, and self-hosted does not imply free. Missing witness votes fail closed.
The exact old witness and whole row are retained as regression fixtures; true
positive and explicit-negative controls must still pass.

The final content audit of another live run caught an unsupported manual-backup-
habits/data-loss inference. An extra deterministic rejection guard now holds
authored causal/evaluative additions (including risk, implication, and required
manual intervention) unless the whole assertion is verbatim in a selected passage.
This guard never approves a claim; source authority and both semantic reviews still
apply. A genuine source-stated risk survives. The guard may conservatively withhold
a reasonable inference, rather than present that interpretation as a sourced fact.
Generated property hypotheses retain their existing independent semantic checks.

Counterarguments now require an explicit source statement for the whole assertion:
it must occur verbatim in a selected passage and still pass both semantic reviews.
A live test showed that an inferred criticism could otherwise be phrased without
the causal cues above (some internet-dependent functions were promoted into a
conditional conflict with offline use). This section-wide safeguard deliberately
withholds inferred criticism rather than attach a citation to it. Comparison facts
retain their independent source checks; a genuine literal criticism remains eligible.

Negative comparison conclusions also preserve source scope. A selected witness
qualified by “built-in,” “by default,” or “free edition/version/plan” cannot disprove
a broader requirement that omits that qualifier. A live regression retains the
explicit absence of built-in backup tools while withholding the overextended claim
that no documented automation mechanism exists. Valid underlying facts stay visible.

## Incoming email: draft-only integration (S735)

`email_research_drafts.py` now connects held email requests to this process through
an explicitly approved public brief. It preserves request identity, source and
spending history, runs one bounded round at a time, and saves drafts without a
send path. The existing email poll dispatches its observer asynchronously.
Real-email deployment starts in observation-only mode; automatic research and
sending are not enabled. See [the runbook](EMAIL-RESEARCH-DRAFTS.md) and
[validation record](evaluations/s735-email-research-drafts/README.md).
