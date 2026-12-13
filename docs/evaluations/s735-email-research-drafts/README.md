# S735 — email research in draft-only mode

Buddy authorized implementation and synthetic public draft-only testing on
December 13, 2026. The validation allowance was $5 total. No new email sender,
client send, provider route, or schedule was enabled.

The implemented path observes existing held email requests on their own host,
requires an operator-approved public packet bound to the current request,
reserves spending in the email agent's ledger, processes one research round
per invocation and saves a review draft. Existing email handling keeps ownership
of the original request. The new code has no send function. Real-email configs
on CIRRUS and CUMULUS1 use `run_approved: false` and empty approval maps; only
local metadata observation is active. No eligible real requests were found in
the initial scans. Private mail contents were not brought into cloud chat.

Three live synthetic public investigations used the existing approved Claude
Sonnet 5 drafting route on CUMULUS1 and the independent source checker on
CUMULUS2. The latter was verified on the owned CUMULUS2 host: NVIDIA GB10,
one local vLLM serve process, and `qwen3.8-27b-fp8` at the configured service
address. It does not listen on loopback; the configured LAN endpoint was checked.

| Public fixture | Original live disposition | Rounds |
|---|---|---:|
| SQLite incremental backup API | Complete checked draft | 2 |
| Python stable sorting | Complete checked draft | 1 |
| Python JSON non-ASCII output | Partial checked draft; no new evidence | 6 |

The JSON run exposed an excerpt ending before the requested parameter-value
explanation. Parameter/value-aware passage selection fixed the actual saved
public-page case and has a synthetic regression. It also exposed optional
version-history and custom-encoder questions becoming new work. Follow-up
planning now stays within the original hard requirements. Original failed and
partial outputs were retained, not relabelled as successful runs.

A bounded manual reassessment used the same JSON session budget and saved
sources, with no new searches. It still held the conclusion because the draft
attached incomplete historical excerpts alongside supporting current sources.
This was a valid source-check hold. The initial citation-repair qualification
accidentally loaded the deployed checker: `research_task.py` prepends its own
repository to `sys.path`. Its receipt is retained as an invalid candidate test.
The corrected qualification imports the candidate checker explicitly before that
shared module and records the loaded module paths before any inference.

Full raw public checkpoints and receipts remain on CUMULUS1 under
`~/model-evaluation/s735-email-research-drafts/`. These are public synthetic
fixtures, not live client mail. The sanitized validation summary accompanies
this record. Budget reservations are conservative allowances, not charges.

Before any automatic reply promotion, retain the privacy approval boundary,
qualify more varied requests and final recipient/thread handling, and preserve
uncertain-send holds plus actual Sent Mail evidence. An incomplete evidence
result is a legitimate draft disposition, never a claim of a completed answer.

The shared Cowork worklist/runtime-registry files had concurrent unrelated
edits and were left untouched. The application runbook is
[Email research drafts](../../EMAIL-RESEARCH-DRAFTS.md).

## Final citation-repair qualification

The corrected candidate qualification passed on CUMULUS1/CUMULUS2. It reconstructed
the saved failed public claim and its citation lists, obtained fresh owned-machine
source verdicts with source URL bindings, removed only citations independently
classified as insufficient, and ran the complete checker again. The unchanged
original requirement was then `supported`. No paid drafting call or search was
made in this qualification. The original six-round partial result remains partial;
this is a separately labelled repair validation, not a relabelled full live run.

The repair is bounded to once per investigation. Contradictory evidence, missing
votes, unknown sources and absent support cannot be discarded. Exact facts already
checked are retained if a later repair fails. Synthetic regressions cover these
boundaries as well as the full recheck requirement. A source list alone never
qualifies a claim.

Production is ready for a controlled draft pilot, not automatic reply promotion.
Real-email observation remains local with automatic research off. Public packets
must be explicitly approved; protected work remains on its existing local path.
