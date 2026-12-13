# Draft-only email research

This is a shadow worker. It observes existing held research requests, saves a
separate review draft, and never changes their intake ownership, answer memory,
send status, or delivery receipts. Existing email handling continues unchanged.
There is no send command, no SMTP dependency, and no live-delivery mode.

## Privacy gate

An operator-owned `config/email-research-drafts.json` enables `mode: draft-only`
and names the exact host. With no config the entry point is inert. `scan` uses
existing allowlisted clients, research holds, current needs-review turns, the
three-day age limit, and the attachment inventory. Safety holds, send holds and
attachments are not adopted. Raw mail stays on its host. Unapproved requests
produce only a local `privacy_review` record with an opaque request ID and a
snapshot digest; no question text enters a search or model call.

An approval maps the request ID to an explicitly public question, requirements,
optional official domains and seed URLs, source snapshot digest, public packet
digest, expiration, approved_by (`Buddy` or `operator`) and a basis. This is a
host-local trusted operator action, never model self-approval or text from an
email. Bind the digest to the current full question and the exact local thread
context. Editing the packet, changing context, revoking approval or expiration
prevents work. Private/financial briefs cannot use this public worker. Automatic
privacy classification of arbitrary emails has NOT been qualified; do not
replace this gate with a keyword filter or a model's unverified assertion.

## Limits and recovery

Required configuration: `request_usd` (maximum 5), `daily_usd` (maximum 10),
`lifetime_usd` (maximum 50), `round_timeout_seconds` (maximum 1800), and
`approvals`. Optional `total_runtime_seconds` defaults to a maximum of 3600.
The initial qualification uses $1.50 per fixture and a $5 lifetime ceiling.

The queue reserves its entire allowance transactionally in the existing email
agent ledger under that agent's run lock. Its daily limit is no larger than the
configured email limit; existing recorded request spending reduces the new
allowance. Reservations are retained conservatively even after success or an
uncertain call. Actual model/search estimates are reported separately. A stable
request ID cannot obtain another allowance. A continued job older than 24 hours
must fit the daily allowance again before its reservation date is renewed.
Existing foundation per-call/session/host limits still apply. This does not
retroactively repair cost attribution in other legacy workers; qualification
for automatic delivery must reconcile all provider charges for a real request.
Requests with legacy fallback charges or unfinished send/attempt accounting
are held rather than treating an incomplete ledger as spare budget.

`work` handles at most one research round per invocation, choosing the oldest
last-served queued job. A process-owned lock prevents concurrent workers and is
inherited by the child, so killing the parent cannot orphan an unowned paid run.
A timeout kills the child's process group and holds the request for review. A
prior `working` record without a lock owner becomes `interrupted_review`.
In-flight calls are never automatically repeated, nor are their reservations
refunded. A clean `paused` checkpoint resumes with the same session, source
history, round count and budget. Ten rounds remain the maximum; extension
requests are saved for review and never started by the draft worker.

Official-domain queries and operator-specified seed pages improve retrieval.
Up to six search candidates are ranked and fetched until two usable pages are
found; authority is still established independently by the existing checker.
A later question may retrieve a different section of the same URL, with a
2,400-byte per-page cap (inside the checker’s 2,500-character bound) and the existing total context cap. Stable requirement
IDs and exact independently checked facts persist across draft rewrites. A
narrow fact never becomes proof of a broader requirement.

## Output and operation

Run from the installed application with its normal Python environment:

```
python email_research_drafts.py scan
python email_research_drafts.py work
python email_research_drafts.py tick
python email_research_drafts.py status
```

`tick` scans and runs one round. Status prints counts only. The private local
queue is `data/email-research-drafts/<hashed request ID>/`, with mode-0600
`job.json`, `state.json` and `draft.txt`. The draft contains exact checked facts
and citations, first verification rounds, original requirements and unknowns.
There is no generative final rewrite that could add unchecked factual claims.
Statuses distinguish complete draft, partial draft, inconclusive investigation,
operational failure, privacy hold, budget hold, supersession and interrupted work.
A zero CLI exit or a round-limit stop does not qualify an answer for delivery.

The existing email agent dispatches a detached `tick` after completing its poll
and releasing its email lock. No config means no process or behavior change.
With draft-only config, this captures eligible requests. Only an explicit
`run_approved: true` enables automatic execution of approved public rounds;
otherwise the hook observes locally and `work` is operator-invoked. It never
blocks the existing email service. No new timer is
installed. The initial deployment uses `run_approved: false` and an empty approval map:
local metadata capture only, with zero new model/search calls for real mail.
Before delivery promotion, qualify multiple live public questions, whole-request
cost accounting, privacy handling and final recipient/thread/attachment behavior.
Existing uncertain-send holds and actual Sent Mail proof must remain authoritative.

## Bounded citation repair

The public JSON fixture exposed a draft citing several documentation versions
for one statement. Some selected passages established the statement and others
were incomplete. The strict source checker correctly held the whole statement.

Independent witness reviews now retain the exact source URL with each verdict.
Once per investigation, the caller may remove a citation marked `insufficient`
only when every original citation has a complete, uniquely source-bound verdict,
at least one source entails the unchanged claim, and no source contradicts it.
Missing votes, unknown/unretrieved URLs, failed authority checks, contradictory
sources and claims with no supporting source remain held. Claims are never
rewritten by this repair. A derived draft must pass the same format validator
and the entire source checker again, including source authority, exact witnesses,
neutral requirement checks and independent witness review. Failure retains the
previous checked result. Original and derived drafts, removed citations and
both check results remain auditable. No extra paid drafting call is introduced.
