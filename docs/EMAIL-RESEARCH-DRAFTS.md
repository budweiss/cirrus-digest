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

## Incoming private-email pilot (S735)

Buddy authorized a controlled incoming-email pilot on December 13, 2026, with
all private contents local and all outputs draft-only. The separate
`email_local_pilot.py` runs on **CUMULUS1 only**, through the existing poll hook.
Its host-local `local_pilot` config enables at most three new eligible held
requests over at most 48 hours. CIRRUS remains observation-only. There is no new
timer or service. The public worker's `run_approved` remains false.

This first private stage drafts against locally stored request/history evidence;
it does not issue web searches or run the public ten-round research adapter.
Missing external evidence is held for review. The ten-round public worker still
requires a separately approved public packet; no model may declare an email safe
for cloud use. This is deliberately narrower than full private web research.

The model route is CUMULUS1's qualified GPT-OSS:120B through its existing local
compatibility service (127.0.0.1:8000) to native Ollama (127.0.0.1:11434). Before
inference the worker verifies both owning processes, pins the reviewed gateway
code, restricts the provider/model, and uses the unchanged capability admission.
A child-process network guard allows only the local compatibility endpoint.
There is no cloud fallback, search, mailer, model action tool, or send promotion.
The gateway review established fixed native local forwarding and metadata-only
telemetry. No private bodies are returned to cloud orchestration.

Draft state lives under `data/email-research-drafts/local-pilot/<opaque ID>/`,
0700 directories and 0600 files. The source conversation's state, answer and
send receipts remain unchanged. The original request identity and durable
attempt ledger are reused; prior attempts, uncertain work and human-review
holds are not reset. Each new request retains the shared six-call/600-second
ceiling (the local workflow normally needs two to four calls). Every model call
rechecks pilot activation and source eligibility. Crashes, expiry, duplicates,
source changes and the three-request ceiling stop further work. Reservations
and interrupted receipts remain, even after disabling or re-enabling the pilot.

`last-local-pilot.json` is metadata-only: status, timestamp, local privacy and
send-disabled flags. Drafts and private review state must be inspected on the
owning machine. Disable by setting `local_pilot.enabled` false; no restart is
needed. Expiration disables future starts automatically. Preserve the ledger.

Qualification: 245 combined regression tests passed on the MacBook. On
CUMULUS1 two synthetic real-route cases passed: a supplied meeting note produced
a checked draft, and an unsupported temperature question held for evidence.
Both used two local GPT-OSS calls, no cloud calls, and left live state unchanged.
Receipts are local at `~/model-evaluation/s735-private-email-pilot/`.
No real request was present at the initial scan; that is not a real-email success
claim. Review actual pilot outcomes before extending its duration or scope.
