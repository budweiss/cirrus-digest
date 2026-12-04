# S710 — preserve attachment evidence before text-only research

A document-formatting request was classified as an answer. The generic file detector
recognized spreadsheets, not Word formatting; the research worker then received only
the question and conversation history. Its missing-document conclusion never checked
the immutable original email, which contained a Word attachment.

## Repair

- Explicit Word/document formatting routes to deliverable/file work across projects,
  preserving refusal, resend and confirmation gates. Intake restores attachment
  metadata from immutable MIME if its process-local cache is absent after restart.
- The research worker checks that original MIME before starting its attempt ledger.
  Attachments, unavailable evidence, malformed MIME or over-limit MIME produce a
  visible existing file-worker handoff. No attachment text is sent to models.
- Existing attempts, conversation history and send holds are retained. This is not
  a newly qualified automatic document-building worker; unsupported file work remains
  a visible Cowork task rather than spending a research ladder on missing context.

## Verification

Synthetic DOCX only, generated in a temporary root. The end-to-end regression covers
original MIME -> attachment inventory -> intake route/lifecycle -> legacy held-request
research guard -> callback eligibility. It proves zero research/model/send calls,
no attempt row, unchanged conversation evidence and no repeat research pickup.
Missing-MIME and safety/non-file negatives are covered; existing plain-text research
success and delivery-uncertainty tests continue to run.

MacBook: 72 research/lifecycle/uncertainty tests pass; intake selftest passes.
An in-memory mutation disabling the research attachment guard makes the new
end-to-end test fail. No real mail, manuscript, credentials or model calls in tests.
