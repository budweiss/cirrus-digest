"""Completeness checks for the CUMULUS supervisor (Skywarden) — S67.

WHY THIS EXISTS
---------------
Buddy, 2026-08-18: "why didn't Skywarden catch this? We need to make sure events
running on CUMULUS are monitored for COMPLETENESS and either corrected or called
to our attention."

On 2026-08-18 `cirrus-hoaleads.service` — Bill's live HOA research — ran, exited
0, and accomplished nothing:

    discovery: 61 candidates -> council_kept: 0 -> 0 new, 0 updated
    refresh:   5 attempted   -> refreshed: 5  -> found_new_info: 0

Skywarden reported "all clear". It was right by its own definition and useless
by ours, because `heartbeat.py` asks exactly two questions: is any unit
`systemctl is-failed`, and are credentials healthy. The service exited cleanly,
so the answer was no. **Skywarden was a LIVENESS monitor. A job that runs, exits
0, and produces nothing was invisible to it by design.**

The root cause of that particular zero was that Kent County migrated
co.kent.de.us -> kentcountyde.gov and the new domain 403s automated fetchers —
so the deep dive's authoritative source silently went away. Nothing in the stack
could tell "the source is gone" from "quiet day". That is the class of failure
this module exists to catch, not the one bug.

THE DESIGN, AND WHY IT IS NOT AN LLM CALL
-----------------------------------------
Deterministic and free, same as `heartbeat.py`: it reads the job_status ledger
every job already writes and applies an explicit per-job rule. It runs on the
60s heartbeat tick, so it cannot cost anything or hang. When it fires, the
EXISTING escalation path takes over — heartbeat returns ok=False, which triggers
the reasoning pass, which can investigate and either correct or notify. We are
adding the missing *signal*, not a second escalation mechanism.

ONE ZERO IS NOT A FAILURE. A research job legitimately has quiet days; alerting
on every one trains Buddy to ignore the alert, which is the same outcome as no
alert. So each rule carries a consecutive-zero threshold, and state persists
across ticks. The threshold is the whole point, and it comes from how often the
job really produces: the S707 measurement set `hoaleads` at two weeks, because
since S537 a quiet week is ordinary there.

ADDING A JOB: put it in RULES. A job with no rule is NOT silently ignored —
`unmonitored_jobs()` reports it, so the gap is visible rather than assumed.
"""

import json
import math
import os
import re
import time
from datetime import datetime
from pathlib import Path

APP_DIR = Path(os.environ.get("CUMULUS_APP_DIR", Path.home() / "cirrus-digest"))
STATUS_PATH = APP_DIR / "logs/jobs-status.json"
STATE_PATH = APP_DIR / "logs/completeness-state.json"


class Rule:
    """How to read 'did this job actually produce anything' from its status note.

    `produced_patterns` are regexes whose FIRST capture group is a count of
    something the job produced. The job is unproductive for a run when every
    pattern that matches yields 0 — a pattern that does not match at all is
    ignored, so a note-format change degrades to "can't tell", never to a false
    all-clear.
    """

    def __init__(self, name, produced_patterns, max_zero_runs, why,
                 zero_phrases=(), produced_phrases=(), fail_phrases=(),
                 evidence=(), idle=()):
        self.name = name
        # S825: (first day, last day) spans when a clean run is meant to produce nothing.
        # Dated, so the check comes back by itself; failed, overdue and blind runs still alarm.
        self.idle = tuple(idle)
        self.produced_patterns = [re.compile(p, re.I) for p in produced_patterns]
        # S81, the mirror image of zero_phrases and found the same way -- by
        # running this against the LIVE CUMULUS ledger instead of a fixture.
        # billsnow writes "sent material update", billnewdev writes "sent":
        # both mean the job did its whole job, and neither carries a digit, so
        # every count regex missed and all three were reported "unreadable"
        # FOREVER. unreadable flips ok=False, so Skywarden's heartbeat had been
        # permanently unhealthy on three jobs that were working perfectly --
        # a check that fires on correct behaviour is one you teach yourself to
        # ignore, which costs more than having no check.
        self.produced_phrases = tuple(pp.lower() for pp in produced_phrases)
        # Literal phrases that MEAN zero without carrying a number. Jobs write
        # prose, not just counters -- hoaleads' real note is "no genuine leads",
        # which no count regex can match. Without this the check reports
        # "unreadable" forever and the alert never fires. (Found on the very
        # first live run against CUMULUS's ledger, S67.)
        self.zero_phrases = tuple(z.lower() for z in zero_phrases)
        # S146. Phrases meaning "the job ran, and what it produced proves it did
        # not actually look". Checked BEFORE zero_phrases, because such a note
        # usually contains a zero phrase too: "no new leads (swept 0 plus, ...)"
        # is literally true and completely misleading -- nothing was searched.
        # A quiet week and a blind week read the same in the count; only the
        # evidence distinguishes them, which is why the evidence is in the note.
        self.fail_phrases = tuple(f.lower() for f in fail_phrases)
        # S150. Words whose numbers are DELIBERATELY not production -- sweep
        # evidence, backlog sizes, counters a human reads to tell a quiet run
        # from a broken one. Declaring them is not documentation: runner/
        # rule_note_lint.py fails when a job writes a number that is neither
        # captured by a pattern nor listed here, which forces the question
        # "production or evidence?" to be ANSWERED for every counter a job
        # emits, instead of being decided by accident.
        #
        # Three bugs in two days came from that ambiguity, in both directions:
        # hoaleads wrote "1 found_new_info" that no pattern captured (real work
        # scored as zero), and vendormail counted "13 open" -- a standing
        # backlog -- as production, which made its rule unfireable.
        self.evidence = tuple(e.lower() for e in evidence)
        self.max_zero_runs = max_zero_runs
        self.why = why

    def idle_on(self, day: str) -> bool:
        return any(first <= day <= last for first, last in self.idle)

    def productivity(self, note: str):
        """(produced_total, matched_any). matched_any=False means unreadable."""
        n = (note or "").lower()
        for phrase in self.fail_phrases:
            if phrase in n:
                return -1, True          # -1: ran, but proved it saw nothing
        # zero_phrases win over produced_phrases: "no material change" and
        # "nothing to send" are the explicit statements of a quiet run, and a
        # note can contain both ("nothing to send, so nothing sent").
        for phrase in self.zero_phrases:
            if phrase in n:
                return 0, True
        total, matched = 0, False
        for phrase in self.produced_phrases:
            if phrase in n:
                total, matched = total + 1, True
        for pat in self.produced_patterns:
            m = pat.search(note or "")
            if m:
                matched = True
                try:
                    total += int(m.group(1))
                except (ValueError, IndexError):
                    pass
        return total, matched


# Explicit per-job rules. Thresholds reflect how often each job SHOULD produce.
RULES = {
    # Bill's HOA research. Refreshes 5 properties/day on an alphabetical
    # rotation; a day where none of the 5 yields anything is plausible, three in
    # a row means the source is gone (which is exactly what happened when Kent
    # County moved domains and started 403-ing us).
    # S150. This rule could not read the note the job actually writes.
    # `found_new_info["'\s:]+(\d+)` expects the count AFTER the word
    # ("found_new_info: 1"); hoa_daily_research writes it BEFORE ("1
    # found_new_info"). So the ONE signal that marks a productive refresh was
    # invisible, and the job banked zero-runs while working. Measured over eight
    # nights: found_new_info ran 0,3,0,1,0,0,1,1 -- half those nights were
    # productive and none of them counted.
    #
    # Same defect as billnewdev's on 2026-09-10, and the same lesson: the rule
    # and the note are one contract, and nothing was checking that they agreed.
    #
    # The `why` was wrong too, which is worse than unhelpful -- it sent the
    # reader at the county source. Those eight nights all read
    # `directory ok=True rows=224`; the source has never been the problem. What
    # is actually happening is the council keeping 0-2 of ~57 fresh candidates,
    # which is a quality gate doing its job, not a fault.
    "hoaleads": Rule(
        "hoaleads",
        [r"(\d+)\s+new\b", r"(\d+)\s+updated", r"(\d+)\s+lead",
         r"(\d+)\s+found_new_info", r"found_new_info[\"'\s:]+(\d+)"],
        zero_phrases=("no genuine leads", "no new leads", "no leads"),
        # The one genuinely broken case, and the job already says it in these
        # words. Caught on the FIRST run, not after three -- a directory that
        # stopped answering is wrong immediately.
        # S707: "of 0 candidates" joins it. Web plus X search return ~120
        # candidates every night (60-130 over 64 runs, 10-01..12-03, never
        # 0), so zero means search itself went blind, and that is wrong on the
        # first run too. It also pays for the longer threshold below.
        fail_phrases=("directory failed", "of 0 candidates"),
        # S707, 2026-12-03 (Buddy: "go ahead and fix the Skywarden hoaleads
        # rule"). Was 3, set against October, when the same ~54 articles came
        # back daily and were re-kept as `updated`. S537 (10-29) rests an
        # article for 60 days after 3 rejections, so the screen now sees ~10-20
        # fresh articles a night and keeps a few percent. Measured 11-17..12-03:
        # 13 of 17 runs zero, streaks of 7 (11-17..11-23), 2 and 4+. At that
        # rate a 3-run rule fires most weeks on a working job (it did:
        # tw-9e12c1c7ae, docs/evaluations/s707-hoaleads-zero-keeps/). 14 runs
        # should false-alarm about twice a year at the current rate.
        max_zero_runs=14,
        why="Bill's HOA deep dive produced nothing (0 new, 0 updated, 0 "
            "found_new_info) for two weeks of runs. Week-long zero streaks are "
            "normal since S537: ~100 of the ~120 nightly search results rest "
            "after earlier rejections, the screen sees ~10-20 fresh articles "
            "and keeps a few percent, and the refresh finds new info about one "
            "night in five. Read the note's own numbers FIRST: `swept N fresh "
            "of M candidates` should show M near 120 (far lower means a search "
            "source stopped answering) and `directory N rows` means the county "
            "source answered. Then check the journal for `local screening "
            "unavailable` or a failed council fallback every night: a screen "
            "that fails nightly keeps nothing. `DIRECTORY FAILED` and `of 0 "
            "candidates` fire on their own without waiting for this threshold.",
        # The sweep evidence added this session. Counting it would make
        # "0 kept of 58 swept" read as productive and delete the rule.
        evidence=("refreshed", "fresh", "candidate", "candidates", "kept", "directory"),
    ),
    # Business-idea pipeline (CIRRUS today, may move to CUMULUS). Generation is
    # adversarially filtered on purpose, so zero KEPT ideas is normal for a day
    # or two; a week of zero means the critique has drifted too harsh — the
    # exact failure S67 caught once already and calibrated against controls.
    "businessideaideate": Rule(
        "businessideaideate",
        [r"(\d+)\s+kept"],
        max_zero_runs=7,
        why="No ideas survived critique for a week — re-measure the critique "
            "against the recorded controls above _CRITIQUE_SYSTEM before "
            "assuming the pipeline is fine.",
        evidence=("generated", "rejected"),   # inputs and discards; `kept` is the output
        # S150: the job writes "FAILED: <reason>" when it crashes. Without
        # this the rule scores a crash UNREADABLE -- "the note format changed"
        # -- which is a different and much less useful statement.
        fail_phrases=("failed:",),
    ),
    "businessideascan": Rule(
        "businessideascan",
        [r"(\d+)\s+new"],
        max_zero_runs=5,
        why="Intake admitted nothing for five runs — check the local prefilter "
            "is not over-rejecting and that the email/RSS sources still fetch.",
        evidence=("rejected", "email", "emails"),  # swept volume and discards, not output
        # S150: the job writes "FAILED: <reason>" when it crashes. Without
        # this the rule scores a crash UNREADABLE -- "the note format changed"
        # -- which is a different and much less useful statement.
        # S769: its S79 watchdog writes "HUNG — killed by watchdog after N
        # min". Same reasoning: the run produced nothing because it never
        # finished, not because the note changed shape. First seen live 12-17.
        fail_phrases=("failed:", "killed by watchdog"),
    ),
    # ALOPECIA daily collector (S96). RCW's research monitor, daily 05:45 on
    # CUMULUS. Four sources: PubMed, ClinicalTrials.gov, NAAF, medRxiv.
    #
    # THE SIGNAL IS `found`, NOT `new`, AND THAT IS THE WHOLE RULE.
    # The note is "%d found, %d new". `new` is the tempting one and it is the
    # wrong one: this corpus is nearly static by design (S95 — the first brief
    # covered 108 items and a normal day adds 0-3), so "0 new" is an ordinary
    # Tuesday. A rule keyed on `new` would fire most weeks and be muted inside
    # one (T9), which costs more than having no rule.
    #
    # `found` is the number the four sources actually returned. Zero means every
    # one of them came back empty, which is not a quiet day: these are whole
    # databases answering a standing query, and today's real run was
    # PubMed 4 + ClinicalTrials 87 + NAAF 10 + medRxiv 0 = 101.
    #
    # WHY 2 RUNS AND NOT 3. A run where every collector ERRORS already reports
    # ok=False (`healthy = len(errors) < len(COLLECTORS)`) and is heartbeat's
    # problem, which completeness skips. So a zero that reaches this rule is the
    # nastier kind: the collectors ran WITHOUT error and returned nothing —
    # an API version change or a silently-rejected query answering 200-with-
    # empty-results rather than failing. hoaleads gets 14 runs (S707) because
    # it screens ~10-20 fresh articles and refreshes 5 properties a day, so a
    # real zero is the usual night there.
    # Four databases returning empty on the same day is not plausible twice.
    #
    # This is the 2026-08-18 shape aimed at the job most exposed to it: a pure
    # collector, where a dead source and a quiet week produce identical output.
    "alopeciacollect": Rule(
        "alopeciacollect",
        [r"(\d+)\s+found"],
        max_zero_runs=2,
        why="The alopecia collector returned NOTHING from any source two runs "
            "running — PubMed, ClinicalTrials.gov, NAAF and medRxiv all empty "
            "without erroring, which is an API/query change, not a quiet week. "
            "Check ClinicalTrials.gov API v2 first (it is ~85% of a normal "
            "day's 101 items, so it alone going empty looks like total "
            "failure), then PubMed E-utilities. RCW's research monitor is "
            "blind until this is fixed.",
        # `found` is the signal; `new` is a subset of it and would double-count.
        # `source`/`error` is the S83 degraded-run counter -- a number a human
        # reads to see that a run succeeded WHILE a source was refusing, which
        # only appears on a rare path and so was never classified until S150.
        evidence=("new", "source", "sources", "error", "errors"),
    ),
    # ALOPECIA weekly brief (S96). WEEKLY, Fri 07:00 — so the threshold is in
    # RUNS and 2 means a FORTNIGHT of briefs carrying nothing. The billsnow
    # shape, not the hoaleads shape; using a daily job's number here would
    # either alarm every week or hide a month.
    #
    # The count is `item`, not the word "sent". "Did it send" is already
    # answered twice over — by the cadence check (192h) and by the fact that a
    # failed send raises before record() is reached, so the job simply goes
    # stale. The question left for THIS rule is the one nothing else asks:
    # the brief went out and had NOTHING IN IT, which means the collector fed
    # it nothing all week.
    #
    # `guard held the rerun` is productive on purpose. That note means today's
    # brief DID go out and this was a second invocation the send-guard stopped
    # (S95). Reading it as zero would alarm on the guard doing its job — a
    # check that fires on correct behaviour is one you teach yourself to
    # ignore (S81).
    "alopeciabrief": Rule(
        "alopeciabrief",
        [r"(\d+)\s+item"],
        max_zero_runs=2,
        produced_phrases=("guard held the rerun",),
        why="Two consecutive weekly briefs carried ZERO items — the brief is "
            "sending an empty shell to RCW. Check alopeciacollect first (its "
            "own rule fires after 2 empty days, so if it is quiet the source "
            "died between collector and brief), then the brief's own window: "
            "from #2 it reads 'since the brief we actually sent', so a bad "
            "state file can silently narrow the window to nothing.",
        evidence=("sent",),   # "brief #3 sent" -- that 3 is an ISSUE NUMBER, not a count;
                              # the produced_phrase "sent" is what marks the send
    ),
    # entity_kb weekly digest — Bill's Delaware HOA research. WEEKLY Mon 05:00.
    #
    # This rule is a HANDOFF THAT WAS NEVER PICKED UP. entity_kb_weekly_digest
    # records a quiet week as ok=True and says why, in its own comment:
    #
    #   "A quiet week is ok=True on purpose: the job RAN. Whether a quiet run
    #    is meaningful is completeness.py's question, not this one, and
    #    conflating the two is how 'ran fine, produced nothing' hid for a
    #    month in S67."
    #
    # It has been asking completeness.py that question since S81 and nothing
    # was listening, because the supervisor could not read the ledger at all.
    #
    # The note is "sent" or the reason, so the signal is phrases, not counts.
    # 3 runs = three weeks: hoaleads (daily) feeds this KB and has its own
    # 3-run rule, so a dead upstream is already caught in days. Three quiet
    # weeks here means the KB itself has stopped changing.
    "entitykbdigest": Rule(
        "entitykbdigest",
        # Separate patterns per counter, the hoaleads idiom: Rule.productivity
        # SUMS its patterns but each one only `search`es, so a single alternation
        # would capture the FIRST number and silently ignore the rest.
        [r"(\d+)\s+new", r"(\d+)\s+updated", r"(\d+)\s+change"],
        max_zero_runs=3,
        zero_phrases=("nothing to report", "no send"),
        produced_phrases=("sent",),
        why="Bill's HOA entity digest has had nothing to report for three "
            "weeks. hoaleads feeds this KB and has its own rule, so if that is "
            "quiet too the county sources are the cause; if hoaleads is "
            "healthy, the digest's own change-detection has stopped seeing "
            "diffs it should see.",
        # S150: the job writes "FAILED: <reason>" when it crashes. Without
        # this the rule scores a crash UNREADABLE -- "the note format changed"
        # -- which is a different and much less useful statement.
        fail_phrases=("failed:",),
    ),
    # Halftime act catalogue (S78) — nightly 06:30, national non-band acts.
    #
    # `found` is the signal and 7 runs is deliberately patient: a normal night
    # is small (3 found on 2026-09-02), so a single zero is an ordinary quiet
    # night and even two or three in a row prove little. A week of zeros across
    # 32 sources does not.
    #
    # `sources` is NOT in the patterns even though it is the more stable number
    # (32 every night). Including it would make the rule unfireable: the Rule
    # SUMS its matches, so 0 found + 32 sources = 32 = "productive", which is
    # exactly the silent failure worth catching — sweeping 32 sources and
    # finding nothing, night after night. It belongs in `why`, as the first
    # thing to look at, not in the arithmetic.
    "halftimecatalogue": Rule(
        "halftimecatalogue",
        [r"(\d+)\s+found"],
        max_zero_runs=7,
        why="The halftime catalogue found nothing for a week. Check the "
            "`sources` count in the note first: if it is still ~32 the sweep "
            "is running and the extractors have stopped matching (a site "
            "redesign); if it has dropped, the source list itself is broken.",
        # `sources` was ALREADY documented above as must-not-count; `new`/`updated`
        # are subsets of `found`. Declaring them makes that reasoning enforceable.
        evidence=("new", "updated", "source", "sources"),
    ),
    # Halftime routing sweep (S79) — nightly 22:00, who is announced near each
    # Steelers home date.
    #
    # THE SIGNAL IS `game(s)`, NOT `event(s)`, and the reason is seasonal.
    # `events` is shows found in the window and is legitimately zero for long
    # stretches — nobody announces anything for weeks. Keying on it would fire
    # through every quiet patch and be muted before the season started.
    #
    # `games_swept` is len(halftime_dashboard.HOME_GAMES) filtered by at_venue
    # — a STATIC list, so it does not fall away in the off-season the way an
    # "upcoming games" query would. It is 7 today and should stay 7 until
    # someone rolls the schedule forward. Zero means HOME_GAMES is empty or
    # unreadable, i.e. the sweep is running over nothing — a config failure,
    # not a quiet week, so 2 runs is enough.
    #
    # Both patterns are listed because the Rule SUMS them: "0 event(s) across
    # 7 game(s)" totals 7 and reads productive, which is correct, while
    # "0 event(s) across 0 game(s)" totals 0 and fires. Listing `event` costs
    # nothing and documents that a quiet night is expected.
    "halftimerouting": Rule(
        "halftimerouting",
        [r"(\d+)\s+event", r"(\d+)\s+game"],
        max_zero_runs=2,
        why="The routing sweep swept ZERO games twice running — this is not a "
            "quiet announcement week, it is the sweep running over an empty "
            "list. Check halftime_dashboard.HOME_GAMES is populated and "
            "readable; games_swept is a static count (7 as of 2026-09-02) and "
            "should not move until the schedule is rolled forward.",
        evidence=("unusable",),   # rows it could not use -- a quality counter, not output
        # S825: Justin's 2026 slate ended 12-20 (the 12-27 game is listed without an act, his
        # choice), so zero games is right until the next schedule is loaded.
        idle=(("2026-12-21", "2027-08-01"),),
    ),
    # Bill's other two client jobs — weekly, and they SEND him email, so a
    # stalled one is directly client-visible. Weekly cadence means the
    # threshold is in runs, not days: 2 runs = two weeks of silence.
    "billsnow": Rule(
        "billsnow", [r"(\d+)\s+sent"], max_zero_runs=2,
        zero_phrases=("no material change", "nothing to send", "no change"),
        produced_phrases=("sent",),          # S81: the real note is "sent material update"
        # S150, found by the rare-path lint: the job records a bare "send
        # failed" when SMTP refuses, and the rule scored that UNREADABLE --
        # "the note format changed" rather than "Bill did not get his brief".
        # Never in the ledger on a working week, which is why nothing caught it.
        fail_phrases=("send failed",),
        why="Bill's snow outlook has sent nothing for two weeks — confirm the "
            "weather research still returns data before assuming a quiet season.",
        # S825: quiet weeks send nothing by design outside 12-28..03-29, when every Monday
        # sends (S809). This alarmed 88 times from 12-07 on.
        idle=(("2026-12-01", "2026-12-27"), ("2027-03-30", "2027-11-30")),
    ),
    # S142, 2026-09-10. max_zero_runs was 2 and it fired on the ordinary case.
    # Measured that day: the PLUS layer carries 9 qualifying (>=50u, Kent+Sussex)
    # project areas for all of 2026 through 10 September — roughly one a month
    # against a WEEKLY job. Two consecutive empty weeks is therefore the modal
    # outcome, not a signal, and a rule that fires more often than not is one
    # you teach yourself to ignore (the same cost S81 recorded for the three
    # permanently-"unreadable" jobs).
    #
    # Widening it is only safe because the note now proves the sweep happened:
    # bill_newdev_weekly._swept() appends "swept N plus, N dev-app, N permit" to
    # the quiet-week note, so a source that has gone silent is visible on the
    # FIRST quiet run and does not have to wait for any threshold at all. The
    # threshold now only has to catch a slow drought, which is what six weeks is.
    #
    # Those counts are kept OUT of produced_patterns for the halftimecatalogue
    # reason, which applies here exactly: Rule.productivity SUMS its matches, so
    # 0 new + 546 swept = 546 = "productive" would make this rule unfireable and
    # silently delete the check.
    # S148. clientcontact (daily 01:00, CIRRUS) reports whether each client has
    # heard from us. Its PRODUCTIVE case is "all clients current" -- a day with
    # no finding is the good day -- so counting findings would have it stall
    # every healthy week. What must never pass silently is a sweep that could
    # not LOOK, which the job records as ok=False and this catches as a fail
    # phrase on the first run.
    "clientcontact": Rule(
        "clientcontact", [r"(\d+)\s+sends"], max_zero_runs=999,
        zero_phrases=(),
        # S152: the job now also reports SELF-SERVE TOOL USE, which is a
        # different question from contact and produces a note shape this rule
        # could not read at all -- caught by T93's rare-path samples the moment
        # the shape was added, before it ever reached a ledger.
        produced_phrases=("all clients current", "quiet", "nothing at all",
                          "tool unused", "never used"),
        fail_phrases=("unverifiable",),
        # A finding's own numbers -- the age and the limit -- are the report,
        # not production. Counting them would make any finding read as
        # productive regardless of what it said.
        evidence=("d", "sends", "expected"),
        why="clientcontact could not read BOTH mailboxes. It refuses to report "
            "on one, because a half-answer looks exactly like a whole one -- "
            "that is the error it exists to prevent (T90). Check the CIRRUS->"
            "cumulus1 LAN link (runner cirrus-cumulus-link) and both keys.",
    ),
    "billnewdev": Rule(
        "billnewdev", [r"(\d+)\s+new", r"(\d+)\s+lead"], max_zero_runs=6,
        zero_phrases=("no new leads", "nothing new"),
        produced_phrases=("sent",),          # S81: the real note is just "sent"
        # S146: the swept counts are evidence, and zero evidence is its own
        # alarm -- see Rule.fail_phrases. "swept 0 plus" catches a collapsed
        # sweep; "swept unknown" catches an unreadable artifact.
        fail_phrases=("swept 0 plus", "swept unknown"),
        # The sweep counts. Only ever written on a QUIET week, so the live
        # ledger never showed them -- the rare-path hook is what surfaced that
        # they had never been classified.
        evidence=("plus", "dev-app", "permit"),
        why="Bill's new-dev lead check has found nothing for six weeks. Read "
            "the `swept` counts in the note FIRST: if they are still in the "
            "hundreds the DE PLUS/parcel sources are answering and Delaware is "
            "genuinely quiet; if they are 0, or the note says 'swept unknown', "
            "the sweep itself is broken and Bill's feed is silently wrong — "
            "which is how S78 went unnoticed.",
    ),
    # S554: Bill's Monday SAM.gov summary. A quiet week still sends, and it
    # records how many notices it read, so a collapsed read is its own alarm.
    "billsam": Rule(
        "billsam", [r"(\d+)\s+new"], max_zero_runs=6,
        zero_phrases=("quiet week sent",),
        produced_phrases=("sent",),
        fail_phrases=("swept 0 notices", "failed:"),
        evidence=("notices",),
        why="Bill's SAM.gov summary has found nothing new for six weeks. Read the "
            "`swept` count first: about 70,000 notices means SAM.gov is answering "
            "and the search is quiet, so check its filters against sam.gov by hand; "
            "far fewer means the public data file changed.",
    ),
    # S81: the real note is "sent: 2 art, 0 pod, 0 topic" -- none of the old
    # patterns matched it, so Alyssa's digest read as unreadable every day.
    # Counting the PIECES rather than the send keeps a genuinely empty digest
    # ("sent: 0 art, 0 pod, 0 topic") reading as zero, which is the case the
    # threshold exists for.
    "pedagogy": Rule(
        "pedagogy", [r"(\d+)\s+art", r"(\d+)\s+pod", r"(\d+)\s+topic",
                     r"(\d+)\s+sent", r"(\d+)\s+item"], max_zero_runs=5,
        zero_phrases=("quiet day", "nothing to send", "empty digest — skipped (no content/spotlight)"),
        why="Alyssa's pedagogy digest has been quiet for five runs — check the "
            "literacy feeds and podcast transcription still produce.",
        # S150: build_note writes "FAILED: send failed: ..." when the send
        # raises. Without this the rule reads a failed send to Alyssa as an
        # unparseable note.
        fail_phrases=("failed:",),
    ),
    # modelhealth reports "N ok, ... needs-funding". Zero providers OK is a
    # real emergency (every paid model unreachable), so the threshold is 1.
    "modelhealth": Rule(
        "modelhealth", [r"(\d+)\s+ok"], max_zero_runs=1,
        why="ZERO LLM providers healthy — every paid model is unreachable. "
            "Check credentials and provider funding immediately.",
        evidence=("healed", "broken", "needs-funding", "err", "provider",
                  "current", "model", "models",
                  # S263: "1 unchecked" -- a model with no public version to
                  # compare against (medgemma-text, built locally in S258).
                  "unchecked",
                  # S292: "models: 6 current · 1 STALE (qwen3.8:...)" -- a local
                  # model behind its upstream tag; a count to act on, not output.
                  "stale"),   # status counters; `ok` is the signal
    ),
    # Vendor/account mail watcher (S67). Genuinely quiet most days — zero new
    # items is the NORMAL case, so this is only about the scan itself dying.
    # Its own ok=False already covers a failed scan, so the threshold is high
    # and this is a backstop, not the primary signal.
    # S81. Nightly divergent brainstorm (S77). Added the day it failed at 02:00
    # on a transient DNS outage and nobody was told. Its note is
    # "N model answer(s), M rate card(s)", or "FAILED: ..." when it dies --
    # and a FAILED run never reaches here, because check() leaves ok=False to
    # heartbeat. This rule is for the other shape: it runs, exits 0, and every
    # model returned nothing.
    "opportunityscout": Rule(
        "opportunityscout",
        [r"(\d+)\s+model answer", r"(\d+)\s+rate card"],
        max_zero_runs=2,
        why="The scout ran but no model answered twice running — check "
            "provider reachability (llm-ping) and the rate-card fetches before "
            "assuming the prompts went stale.",
        # S150: the job writes "FAILED: <reason>" when it crashes. Without
        # this the rule scores a crash UNREADABLE -- "the note format changed"
        # -- which is a different and much less useful statement.
        fail_phrases=("failed:",),
    ),
    # S150, found by runner/rule_note_lint.py the hour it was written: this
    # counted `open` -- the STANDING BACKLOG -- as production. The live note
    # reads "0 new, 12 re-surfaced, 13 open, 4 noise", so it scored 13 and read
    # as productive while finding nothing new. With a non-empty backlog the rule
    # could never reach a zero run, so max_zero_runs=30 was unreachable and the
    # check was dead. Exactly the trap halftimecatalogue's comment warns about,
    # in a rule written after that comment.
    #
    # `re-surfaced` IS work -- it is the watcher bringing an item back to
    # attention -- so it becomes the second signal. `open` and `noise` are
    # counters a human reads.
    "vendormail": Rule(
        "vendormail",
        [r"(\d+)\s+new", r"(\d+)\s+re-surfaced"],
        evidence=("open", "noise"),
        max_zero_runs=30,
        why="Vendor-mail watcher has tracked nothing for a month — confirm the "
            "inboxes are still reachable rather than assuming a quiet month.",
    ),
}


# Jobs with NO "ran clean but produced nothing" state, and therefore deliberately
# no zero-run rule. S96.
#
# This is a state, not an omission, for the same reason ACCEPTED_FINDINGS is one:
# leaving them in `unmonitored` forever trains us to skim that list, and giving
# them a rule that can never fire is worse — a check that cannot fail
# manufactures confidence. Say which it is, and why.
#
# The bar for being here is strict: EVERY note the job can write is either
# success or a failure that sets ok=False (which is heartbeat's, and which
# completeness skips). If a job can write a third note meaning "ran fine,
# produced nothing", it does not belong here — it needs a rule.
NO_ZERO_STATE = {
    "foundationrenewalcumulus": "Renewal due-check, packet preparation and errors record explicit ok; not-due is valid. Cadence checked independently.",
    "foundationrenewal": "CIRRUS renewal due-check has explicit success/failure; not-due is valid.",
    "foundationrenewalauto": "Unattended renewal records explicit pass/hold/failure; no due records is valid and cadence is checked separately.",
    "immaculatewednesdayreport": "Called after games by immaculatetick, not a Wednesday timer. Sent, off-season and duplicate-suppressed are valid; failed send sets ok=False. Parent tick owns cadence.",
    "fleetcontroller": "Live fleet sidecar freshness and both worker identities are validated by the fixed status feed.",
    # S501: the two S497 timers were reported as 'no completeness rule for'.
    "fleetautoreconcile": "Clearing nothing is its normal run ('0 cleared'); a refusal or stale controller status sets ok=False. A job it leaves is escalated by cirrus_watchdog's stuck-job HUMAN NEEDED finding. Cadence (1 h) is checked separately.",
    "fleetqualify": "'not due', 'deferred while a fleet job runs' and 'renewed' are all correct runs; insufficient evidence or failed verification sets ok=False, and cirrus_watchdog warns 24 h before expiry. Cadence (13 h) is checked separately.",
    "runtimeconfig": "Host configuration is validated live by the status feed.",
    "accesscheck": "Connectivity is binary; failures and cadence are checked.",
    "intake": "A quiet inbox is valid; successful polls and failure status are checked.",
    "immaculatecheck": "Contest checks may be locked/off-season; freshness is checked.",
    "alopeciaagent": "No hypothesis change is valid; failures and cadence are checked.",
    "cumulusdailybrief":
        "Its note is binary by construction: `\"sent\" if ok else \"email FAILED "
        "to send\"` (cumulus_daily_brief.py). The failure path sets ok=False and "
        "is heartbeat's; there is no third state for a zero-run rule to detect. "
        "Cover is complete without one — the cadence check catches a run that "
        "never happened, heartbeat catches a send that failed.",
    # S169 — the deterministic Saturday final-recap email.
    "immaculatesaturdayfinal":
        "Its notes are a closed set: 'sent', 'no active contest — the send "
        "window is closed', and 'already sent today — duplicate send "
        "suppressed' are all ok=True, and each means the job did its whole "
        "job (off-season, a quiet no-op IS the correct run). A failed or "
        "refused send sets ok=False and is heartbeat's. There is no third "
        "state for a zero-run rule to detect.",
    # S253 — the 9am/9pm Immaculate tick (immaculate_tick.py).
    "immaculatetick":
        "Most runs correctly do almost nothing: the contest was already found "
        "this week, or no game has finished. Its note says which; any failed "
        "step (ESPN, the resolve pass, the recap send) sets ok=False and is "
        "heartbeat's. A quiet tick is a correct run, not a zero to count.",
}


def _load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def _save_state(state):
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass          # monitoring must never break the thing it monitors


def unmonitored_jobs(status=None):
    """Jobs in job_status with no completeness rule.

    Reported rather than ignored: a job nobody wrote a rule for is a monitoring
    gap, and the whole lesson of this module is that unmonitored looks exactly
    like healthy.
    """
    status = status if status is not None else _load(STATUS_PATH, {})
    return sorted(set(status) - set(RULES) - set(NO_ZERO_STATE))


FEED_CMD = ["sudo", "-n", "-u", "buddy", "/usr/local/sbin/cumulus_job_status.py"]

# (fetched_at, value). S142: this used to be a bare value with no expiry, which
# in a long-lived daemon meant "cache" spelled "freeze" -- see supervisor_feed.
_FEED_CACHE = None
FEED_TTL_SEC = 60          # one heartbeat tick; the cache's whole purpose


def supervisor_feed(force=False):
    """The run ledger + cadence table, via the root-owned sudo helper. S96.

    WHY THIS IS NOT JUST open(STATUS_PATH). Measured on cumulus1 2026-09-02 as
    the cumulus-supervisor user: /home/buddy is 750, so this account cannot
    traverse it, and APP_DIR defaulted to Path.home()/"cirrus-digest" —
    /opt/cumulus-supervisor/cirrus-digest, which does not exist. `_load` returns
    {} for a missing file and an empty ledger has nothing to complain about, so
    check() reported "all jobs producing" from S67 onward without ever reading a
    single job. The read had to move to something that can actually see the file.

    Returns {"jobs": {...}, "cadence_h": {...}} or None. None means BLIND and
    callers must say so — it is NOT "nothing is wrong".

    Cached for FEED_TTL_SEC (one heartbeat tick), so a single pass does not
    shell out several times.

    S142, 2026-09-10. THE CACHE USED TO HAVE NO EXPIRY, AND THAT IS A FREEZE.
    The old docstring said "cached per process ... `force=True` is what a live
    check uses." Only half of that was true. `force=True` had exactly four
    callers and all four were in selftest() -- NEITHER production reader
    (`_feed_jobs`, `_cadence_table`) ever forced. So in the daemon the first
    call populated the global and every completeness check afterwards judged
    the ledger AS IT STOOD AT PROCESS START, for as long as the service stayed
    up.

    What that looked like on 2026-09-10: the service had been up 26h 0m, and
    heartbeat reported nine jobs overdue -- including accesscheck and intake,
    both 2-hourly, both "last recorded run 26.0h ago". That number was not a
    measurement of either job. It was the daemon's uptime, read back. Every one
    of the nine had in fact run on schedule; accesscheck had run seven minutes
    earlier. The alarm also *healed itself* on every restart, which is what kept
    it looking intermittent instead of monotonic (S141 chased it as a lost-record
    problem and could not reconstruct it -- this is why).

    The tests never caught it because the tests were the only thing passing
    force=True: the selftest exercised a path production does not use, and went
    green for the wrong reason (rule 1).

    A TTL rather than removing the cache: the stated purpose -- one pass, one
    shell-out -- is real and still served at 60s. What is not defensible is a
    cache that outlives the thing it is caching by a day.
    """
    global _FEED_CACHE
    if _FEED_CACHE is not None and not force:
        fetched_at, value = _FEED_CACHE
        if time.monotonic() - fetched_at < FEED_TTL_SEC:
            return value
    import subprocess
    try:
        r = subprocess.run(FEED_CMD, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return None
        d = json.loads(r.stdout)
    except Exception:
        return None
    if not isinstance(d, dict) or not d.get("ok"):
        return None
    out = {"jobs": d.get("jobs") or {}, "cadence_h": d.get("cadence_h") or {},
           # S150: job names this box is actually SCHEDULED to run, from the
           # box's own systemctl. None means the feed could not read it -- which
           # must NOT be confused with "this box runs nothing".
           "scheduled": d.get("scheduled")}
    _FEED_CACHE = (time.monotonic(), out)
    return out


def _feed_jobs():
    """Ledger via the feed, falling back to the local file for a dev checkout."""
    f = supervisor_feed()
    if f is not None:
        return f["jobs"]
    return _load(STATUS_PATH, {})


def _scheduled_here():
    """Jobs this box is scheduled to run, or None if the feed could not say."""
    f = supervisor_feed()
    return f.get("scheduled") if f is not None else None


def _first_seen(names, now, state=None, save=True):
    """When each never-recorded job was FIRST seen declared-and-scheduled here.

    S150. Kept in completeness-state.json beside the zero-run counters. Same
    reasoning as job_status' jobs-declared.json: the stamp cannot live in the
    ledger, because the ledger is written by the jobs and a watcher stamping
    rows into it would be indistinguishable from a job claiming to have run.
    """
    state = _load(STATE_PATH, {}) if state is None else state
    seen = state.get("_first_seen") or {}
    seen = {k: v for k, v in seen.items() if k in names and isinstance(v, (int, float))}
    changed = False
    for n in names:
        if n not in seen:
            seen[n] = now
            changed = True
    if changed and save:
        state["_first_seen"] = seen
        _save_state(state)
    return seen


def _cadence_table():
    """CADENCE_H via the feed. None => cannot judge; the caller must say BLIND."""
    f = supervisor_feed()
    if f is not None and f["cadence_h"]:
        return f["cadence_h"]
    # Dev checkout / selftest: job_status.py sits beside supervisor/.
    import importlib.util
    for cand in (APP_DIR / "job_status.py",
                 Path(__file__).resolve().parent.parent / "job_status.py"):
        try:
            if not cand.exists():
                continue
            spec = importlib.util.spec_from_file_location("_js_cadence", cand)
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            t = getattr(m, "CADENCE_H", None)
            if isinstance(t, dict) and t:
                return t
        except Exception:
            continue
    return None


def overdue_jobs(status=None, now=None, scheduled=None, state=None, save=True):
    """Which jobs have not recorded a NEW run inside their expected window?

    S96, 2026-09-02. Buddy: "any reason it wasn't caught by skywarden?"

    THE HOLE THIS CLOSES
    --------------------
    On 2026-09-02 `pedagogy_daily` hung at 06:00 and was still hung at 09:00.
    Both halves of Skywarden were blind to it, for two different reasons:

      * `heartbeat` asks `systemctl is-failed`. A hung oneshot sits in
        **activating** -- not failed, not inactive. And with the pre-S96
        `TimeoutStartSec=infinity`, the unit was GUARANTEED never to reach
        `failed`, so the one state heartbeat watches was unreachable.
      * `check()` above reads the ledger, but skips any run it has already
        counted:

              if run_id and run_id == js.get("last_run_id"): continue

        The entry still said YESTERDAY, so the run_id never changed, so it was
        skipped on every tick indefinitely. The guard that correctly stops
        double-counting a run also silently swallows "there has not been a new
        run in three days."

    Both are right by their own definitions. Neither asks the simplest question
    there is: **did this job run at all?** That question had no owner anywhere in
    the supervisor -- there was no cadence or age check in it of any kind.

    WHY THE CADENCE TABLE IS IMPORTED, NOT RESTATED
    -----------------------------------------------
    `job_status.CADENCE_H` already holds every job's expected interval with a
    grace window baked in, and it is already maintained -- S81 corrected a
    192h entry for a job that had been daily for months, precisely because a
    cadence looser than the schedule is "a blind spot with a checkmark on it."
    A second copy here would drift from it, and the first symptom of that drift
    would be this check going quiet. One table, one place to fix.

    SCOPE, AND WHY IT CANNOT FALSE-POSITIVE ON THE OTHER BOX
    -------------------------------------------------------
    Only jobs that have an entry in THIS box's ledger are checked. A CIRRUS-only
    job has no entry here, so it is never judged -- otherwise every CIRRUS job
    would read as permanently overdue on CUMULUS and the check would be muted
    within a day (T9). "Never recorded at all" is deliberately NOT treated as
    overdue: from the ledger alone it is indistinguishable from a job that
    simply does not run on this box, and it is already covered on the CIRRUS
    side by job_status.summarize() and placement-audit.

    Returns [] when everything is inside its window. Never raises.
    """
    now = now or datetime.now()
    injected = status is not None
    status = status if status is not None else _feed_jobs()
    CADENCE_H = _cadence_table()
    if CADENCE_H is None:
        # Cannot read the schedule => cannot judge. Say so; do not return [],
        # which reads identically to "everything is on time".
        return [{"job": "(cadence table)", "hours": 0, "age_h": 0,
                 "why": "could not load job_status.CADENCE_H — this check is "
                        "BLIND, which is not the same as nothing being overdue"}]

    out = []
    paused = set() if injected else _maintenance_jobs()
    for job, entry in sorted(status.items()):
        if job in paused:
            continue
        cad = CADENCE_H.get(job)
        if not cad:
            continue                       # no expected cadence => nothing to judge
        epoch = entry.get("epoch") if isinstance(entry, dict) else None
        try:
            stamp = float(epoch)
            if isinstance(epoch, bool) or not math.isfinite(stamp) or stamp <= 0 or stamp > now.timestamp() + 60:
                raise ValueError("invalid timestamp")
            age_h = (now.timestamp() - stamp) / 3600.0
        except (TypeError, ValueError, OverflowError):
            out.append({"job": job, "hours": cad, "age_h": 0,
                        "why": "missing, invalid or future run timestamp — freshness is unverified"})
            continue
        if age_h > cad:
            out.append({
                "job": job,
                "hours": cad,
                "age_h": round(age_h, 1),
                "why": (f"last recorded run was {round(age_h, 1)}h ago, expected "
                        f"every {cad}h — the job is not running, or it starts and "
                        f"never finishes (a hung job never reaches record())"),
            })

    # ── S150. A job that has NEVER recorded a run ───────────────────────────
    #
    # The loop above only judges jobs with a ledger entry, and the docstring
    # gives the reason: from the LEDGER ALONE, "never ran" is indistinguishable
    # from "does not run on this box" -- CADENCE_H is shared, so CIRRUS-only
    # jobs legitimately never appear here.
    #
    # That was true, and it left the worst case invisible. A job's FIRST run is
    # when it is most likely to be misconfigured, and that failure leaves no row
    # to notice. Found 2026-09-11 with clientcontact, a monitor whose entire
    # purpose is noticing silence and which would itself have failed silently.
    #
    # The SCHEDULE breaks the tie, read from the box's own systemctl via the
    # feed. Scheduled here + declared in CADENCE_H + no row, for longer than its
    # own cadence, is not "new" -- it is not running.
    # Only the LIVE path does placement. A caller that injected `status` is
    # unit-testing the stale-detection above with a fixture ledger; asking the
    # box what it is scheduled to run is not part of that question, and adding a
    # BLIND row to every such call would make this check cry wolf on nineteen
    # existing tests -- which is how a lint gets muted (rule 3b). Tests that DO
    # want this path pass `scheduled` explicitly.
    if scheduled is None and injected:
        return out
    sched = scheduled if scheduled is not None else _scheduled_here()
    if sched is None:
        # Say so. An unreadable schedule means this check did not run; silently
        # skipping it is the T8 shape ("a missing file reading as clean") that
        # this module exists to stop.
        out.append({"job": "(schedule)", "hours": 0, "age_h": 0,
                    "why": "could not read this box's timer list, so the "
                           "never-ran check is BLIND — a job that is scheduled "
                           "here and has never run would not be reported"})
    else:
        sched = set(sched)
        never = sorted(j for j in CADENCE_H
                       if j in sched and j not in (status or {}) and j not in paused)
        seen = _first_seen(never, int(now.timestamp()), state=state, save=save)
        for job in never:
            since = seen.get(job)
            cad = float(CADENCE_H.get(job) or 0)
            if not since or not cad:
                continue
            age_h = (now.timestamp() - since) / 3600.0
            if age_h > cad:
                out.append({
                    "job": job, "hours": cad, "age_h": round(age_h, 1),
                    "why": (f"DECLARED AND SCHEDULED on this box but has NEVER "
                            f"recorded a run — {round(age_h, 1)}h since it was "
                            f"first seen, cadence {cad}h. Its timer never fired, "
                            f"or it fires and never reaches record()."),
                })
    return out


def _maintenance_jobs():
    import time
    cfg = _load(APP_DIR / 'config/project_maintenance.json', None)
    if cfg is None:
        cfg = _load(Path(__file__).resolve().parent / 'project_maintenance.json', {})
    try:
        if cfg.get('active') is True and time.time() < cfg['alert_until_epoch']:
            return set(cfg.get('paused_jobs', []))
    except (TypeError, KeyError):
        pass
    return set()


def check(status=None, state=None, now=None):
    """Deterministic completeness pass. Returns a dict; never raises.

    {"ok", "stalled": [...], "unreadable": [...], "unmonitored": [...], "detail"}
    ok=False means: a job has been running clean and producing nothing for
    longer than its rule allows -- escalate.
    """
    now = now or datetime.now()
    injected = status is not None
    status = status if status is not None else _feed_jobs()
    state = state if state is not None else _load(STATE_PATH, {})

    stalled, unreadable, blind = [], [], []
    failed_runs = sorted(name for name, entry in status.items() if entry.get("ok") is False)

    # S96. AN EMPTY LEDGER IS NOT A CLEAN BILL OF HEALTH.
    #
    # This is the generalisation of the single worst finding of 2026-09-02: the
    # supervisor could not read the ledger, _load() returned {} for the missing
    # file, and a dict with no jobs in it has nothing to complain about — so
    # check() reported "all jobs producing" from S67 to S96 having never read a
    # single job. Every individual rule was correct. The input was empty and
    # nothing said so.
    #
    # A box that runs scheduled jobs and reports zero of them is broken, not
    # idle. On a genuinely fresh box this fires once and clears as soon as the
    # first job records, which is the right trade: a false alarm that resolves
    # itself costs a glance, and this silence cost eleven weeks.
    #
    # Only when the ledger was READ here -- an explicitly injected status is a
    # test or a caller who already knows what they passed.
    if not injected and not status:
        unreadable.append("(ledger) — read ZERO jobs. An empty ledger is NOT "
                          "'all jobs producing'; it means the feed is broken or "
                          "no job has ever recorded. This exact silence hid a "
                          "dead monitor from S67 to S96.")

    paused = set() if injected else _maintenance_jobs()
    for job, rule in RULES.items():
        if job in paused:
            continue
        entry = status.get(job)
        if not entry:
            continue                       # never run / not on this box
        # A job that reported failure is heartbeat's problem, not ours. Don't
        # double-report; and don't count a failed run as a "zero" run either.
        if not entry.get("ok", True):
            continue

        run_id = str(entry.get("epoch") or entry.get("last_run") or "")
        js = state.setdefault(job, {"zero_runs": 0, "last_run_id": ""})
        same_run = bool(run_id and run_id == js.get("last_run_id"))
        # S472: deduplicate counting, not the unresolved diagnosis. A repeated
        # heartbeat must not turn a stalled/unreadable run into a healthy one.

        produced, matched = rule.productivity(entry.get("note", ""))
        if produced < 0:
            # S146. The job ran and its own note says it searched nothing --
            # "swept 0 plus, 0 dev-app, 0 permit", or "swept unknown". That is
            # not a quiet week and waiting for a threshold would be wrong: a
            # blind sweep is wrong on the FIRST run, and on 2026-09-10 this feed
            # started emailing the client on quiet weeks, so a blind one reaches
            # him as "We checked 0 built communities". Report immediately.
            blind.append(f"{job} ({entry.get('note','')[:70]!r})")
            js["zero_runs"] = 0
        elif not matched:
            # Note format changed -- we genuinely cannot tell. Surface it as a
            # separate state rather than silently treating it as productive.
            unreadable.append(f"{job} (note not parseable: {entry.get('note','')[:60]!r})")
            js["zero_runs"] = 0
        elif produced > 0 or rule.idle_on(now.strftime("%Y-%m-%d")):
            js["zero_runs"] = 0
        else:
            if not same_run:
                js["zero_runs"] = js.get("zero_runs", 0) + 1
            if js["zero_runs"] >= rule.max_zero_runs:
                stalled.append({
                    "job": job,
                    "zero_runs": js["zero_runs"],
                    "threshold": rule.max_zero_runs,
                    "last_note": entry.get("note", ""),
                    "why": rule.why,
                })
        js["last_run_id"] = run_id
        js["checked_at"] = now.isoformat(timespec="seconds")

    if state is not None:
        _save_state(state)

    unmon = unmonitored_jobs(status)
    # S96: "did it run at all?" -- the question neither half of Skywarden asked.
    overdue = overdue_jobs(status, now)
    parts = []
    if failed_runs:
        parts.append("failed job completions: " + ", ".join(failed_runs))
    for o in overdue:
        parts.append(f"{o['job']}: {o['why']}")
    for s in stalled:
        parts.append(f"{s['job']}: ran clean but produced nothing "
                     f"{s['zero_runs']}x (threshold {s['threshold']}) — {s['why']}")
    if unreadable:
        parts.append("unreadable status notes: " + ", ".join(unreadable))
    if blind:
        parts.append("ran but SEARCHED NOTHING (a blind sweep, not a quiet run): "
                     + ", ".join(blind))
    if unmon:
        parts.append("no completeness rule for: " + ", ".join(unmon))

    return {
        # `unmonitored` alone does NOT flip ok -- it is a to-do for us, not an
        # incident. `unreadable` DOES, because a note we cannot parse is a
        # check that has silently stopped working.
        # S96: `overdue` DOES flip it. A job that has not run is a harder
        # failure than one that ran and produced nothing, and it is the case
        # that went unseen for three hours on 2026-09-02.
        "ok": not stalled and not unreadable and not overdue and not blind and not failed_runs,
        "failed_runs": failed_runs,
        "stalled": stalled,
        "unreadable": unreadable,
        "blind": blind,
        "unmonitored": unmon,
        "overdue": overdue,
        "detail": "; ".join(parts) if parts else "all jobs producing",
    }


# ── selftest ────────────────────────────────────────────────────────────────
def selftest() -> bool:
    """S707: run the checks against a throwaway state file.

    check() saves its state to STATE_PATH, and the selftest drives check() with
    fixture state. Before this, `completeness.py --selftest` overwrote the live
    completeness-state.json with that fixture state wherever it ran, resetting
    every job's zero-run streak (T32: tests never touch live files).
    """
    global STATE_PATH
    import tempfile
    real = STATE_PATH
    with tempfile.TemporaryDirectory() as tmp:
        STATE_PATH = Path(tmp) / "completeness-state.json"
        try:
            return _selftest()
        finally:
            STATE_PATH = real


def _selftest() -> bool:
    import time as _t
    checks = []

    def ck(name, cond):
        checks.append((name, bool(cond)))

    # The ACTUAL note hoaleads writes, found on the first live run -- prose,
    # not counters. The count-regex version reported "unreadable" forever,
    # which would have meant the alert never fired.
    real = "no genuine leads"

    # S96. These fixtures used bare 1/2/3/99 as opaque run-id tokens, which the
    # zero-run rule only ever compared for equality. `epoch` is a REAL unix
    # timestamp in production (job_status.record writes int(time.time())), so
    # once the cadence check started reading it, "epoch: 1" meant 1970 and every
    # one of these jobs read as ~500,000 hours overdue. Anchor the same distinct
    # offsets to now: the run ids stay distinct, and each fixture now means "ran
    # just now", which is what the test was always asserting.
    _NOW_E = int(_t.time())

    ck("the real prose note parses as zero, not unreadable",
       RULES["hoaleads"].productivity(real) == (0, True))
    ck("a counted note still parses",
       RULES["hoaleads"].productivity("2 new, 1 updated")[0] == 3)
    st = {"hoaleads": {"ok": True, "epoch": _NOW_E + 1, "note": real}}
    r1 = check(st, {})
    ck("one zero day does NOT alert", r1["ok"] is True)

    # Same job, consecutive distinct runs. S707: the threshold is two weeks,
    # pinned as NUMBERS so a later edit has to come here and state its case.
    # The measured 11-17..11-23 streak of 7 on a working job must stay quiet.
    state = {}
    for i in range(13):
        r = check({"hoaleads": {"ok": True, "epoch": _NOW_E + 1 + i, "note": real}}, state)
    ck("thirteen zero runs do NOT alert (week-long streaks are normal since S537)",
       r["ok"] is True and state["hoaleads"]["zero_runs"] == 13)
    r = check({"hoaleads": {"ok": True, "epoch": _NOW_E + 14, "note": real}}, state)
    ck("fourteen zero runs DO alert", r["ok"] is False)
    ck("alert names the job", any(s["job"] == "hoaleads" for s in r["stalled"]))
    # S150. This used to assert "kentcountyde.gov" was in the why -- pinning
    # guidance that pointed the reader at the county source. Eight consecutive
    # nights of journal output read `directory ok=True rows=224`; the source has
    # never been the problem, and sending someone there on a false alarm is
    # worse than a bare alert. The why now tells them to read the note's OWN
    # numbers first, which is the thing that actually distinguishes the cases.
    _why = r["stalled"][0]["why"]
    ck("alert's why points at the note's own evidence, not a guessed cause",
       "directory" in _why and "swept" in _why)
    ck("...and names the one thing that IS the source failing",
       "DIRECTORY FAILED" in _why)

    # Productivity resets the counter.
    state = {}
    for epoch in (_NOW_E + 1, _NOW_E + 2):
        check({"hoaleads": {"ok": True, "epoch": epoch, "note": real}}, state)
    r = check({"hoaleads": {"ok": True, "epoch": _NOW_E + 3, "note": "2 new, 1 updated"}}, state)
    ck("a productive run resets the streak", r["ok"] is True)
    ck("streak actually zeroed", state["hoaleads"]["zero_runs"] == 0)

    # The same run seen twice on consecutive 60s ticks must count once.
    state = {}
    for _ in range(5):
        r = check({"hoaleads": {"ok": True, "epoch": _NOW_E, "note": real}}, state)
    ck("re-reading one run does not inflate the streak",
       state["hoaleads"]["zero_runs"] == 1 and r["ok"] is True)

    # A FAILED run is heartbeat's job -- don't double-report or count it.
    state = {}
    r = check({"hoaleads": {"ok": False, "epoch": _NOW_E + 1, "note": "crashed"}}, state)
    ck("failed completion is unhealthy even inside a live wrapper", r["ok"] is False and r["failed_runs"] == ["hoaleads"] and not r["stalled"])

    # An unparseable note must NOT read as healthy.
    state = {}
    r = check({"hoaleads": {"ok": True, "epoch": _NOW_E + 1, "note": "finished"}}, state)
    ck("unreadable note flips ok=False", r["ok"] is False)
    ck("unreadable is reported separately from stalled",
       r["unreadable"] and not r["stalled"])

    # ---- S81: the REAL notes these jobs write, taken off the live CUMULUS
    # ledger. Every one of these read as "unreadable" -- i.e. ok=False, i.e.
    # Skywarden permanently unhealthy -- while the job was working perfectly.
    # Fixtures invented alongside the rule agreed with the rule; only the live
    # ledger disagreed.
    for job, note, want in (
        ("billsnow",   "sent material update",        True),
        ("billnewdev", "sent",                        True),
        ("pedagogy",   "sent: 2 art, 0 pod, 0 topic", True),
    ):
        produced, matched = RULES[job].productivity(note)
        ck(f"{job}'s REAL note parses at all ({note!r})", matched)
        ck(f"{job}'s real note counts as productive", produced > 0 if want else True)
        r = check({job: {"ok": True, "epoch": _NOW_E + 1, "note": note}}, {})
        ck(f"{job} working normally does NOT flip ok=False", r["ok"] is True)

    # ...and a genuinely quiet run must still read as zero, or the fix above
    # would have bought a green light instead of a working check.
    ck("billsnow's quiet note still reads as zero",
       RULES["billsnow"].productivity("no material change") == (0, True))
    ck("an EMPTY pedagogy digest still reads as zero",
       RULES["pedagogy"].productivity("sent: 0 art, 0 pod, 0 topic") == (0, True))
    ck("pedagogy's real empty-send guard note is understood but unproductive",
       RULES["pedagogy"].productivity("empty digest — skipped (no content/spotlight)") == (0, True))

    # ---- S142. billnewdev's quiet-week note now carries the sweep counts.
    # Changing a note format without a test that reads the NEW shape is exactly
    # how S81 happened: three working jobs read "unreadable" forever because the
    # note stopped matching and nothing asserted otherwise. The counts must not
    # leak into the arithmetic -- 546 swept is evidence for a human, not
    # production -- or the rule becomes unfireable and the check silently dies.
    # NOTE (S146): this is a hand-typed copy of what bill_newdev_weekly.quiet_note()
    # builds, and a hand-typed copy is exactly how the rule went dead on
    # 2026-09-10 -- the live path wrote "quiet week sent (...)" for a day while
    # this fixture kept asserting the older string and passing. The two files sit
    # in different trees on CUMULUS and cannot import each other at runtime, so
    # the real guarantee is runner/quiet_note_lint.py (T91), which imports the
    # live function on the Mac and feeds its OUTPUT to this rule. If you change
    # the note, that lint is what will tell you; this line will not.
    _bnd = "no new leads (swept 546 plus, 131 dev-app, 87 permit)"
    ck("billnewdev's new quiet note still reads as ZERO, not productive",
       RULES["billnewdev"].productivity(_bnd) == (0, True))
    ck("...and the swept counts do NOT count as production",
       RULES["billnewdev"].productivity(_bnd)[0] == 0)
    # S146 REVERSED THIS, deliberately. S142 asserted that an unreadable sweep
    # "still reads as zero, not as unreadable" -- i.e. an ordinary quiet week.
    # That was wrong, and it stopped being merely wrong once this feed began
    # emailing the client on quiet weeks: a note saying the sweep saw nothing
    # would have been scored a normal quiet run while Bill was told "We checked
    # 0 built communities". A blind sweep is wrong on the FIRST run; it must not
    # wait on a threshold. -1 is the blind signal; check() reports it and flips
    # ok=False immediately.
    ck("an unreadable sweep is BLIND, not a quiet week",
       RULES["billnewdev"].productivity(
           "no new leads (swept unknown (plus_leads.json unreadable))") == (-1, True))
    ck("a collapsed sweep is BLIND too",
       RULES["billnewdev"].productivity(
           "no new leads (swept 0 plus, 0 dev-app, 0 permit)") == (-1, True))
    ck("...and a blind sweep flips ok=False on the FIRST run, no threshold",
       check({"billnewdev": {"ok": True, "epoch": _NOW_E + 1,
                             "note": "no new leads (swept 0 plus, 0 dev-app, 0 permit)"}},
             {})["ok"] is False)
    ck("...and it is reported as blind, not as stalled or unreadable",
       check({"billnewdev": {"ok": True, "epoch": _NOW_E + 1,
                             "note": "no new leads (swept 0 plus, 0 dev-app, 0 permit)"}},
             {})["blind"] != [])
    ck("a HEALTHY sweep with zero leads is still an ordinary quiet week",
       RULES["billnewdev"].productivity(
           "no new leads (swept 546 plus, 249 dev-app, 33 permit)") == (0, True))
    ck("a real billnewdev send is still productive alongside the new format",
       RULES["billnewdev"].productivity("sent")[0] > 0)
    # Six quiet weeks is the alarm; five is not. Pinned as NUMBERS so a later
    # edit to max_zero_runs has to come here and state its case.
    _q = {"ok": True, "epoch": _NOW_E + 1, "note": _bnd}
    ck("five quiet weeks does not fire (one lead a month is normal)",
       check({"billnewdev": _q}, {"billnewdev": {"zero_runs": 4}})["ok"] is True)
    ck("six quiet weeks DOES fire",
       check({"billnewdev": _q}, {"billnewdev": {"zero_runs": 5}})["ok"] is False)
    ck("a zero phrase beats a produced phrase in the same note",
       RULES["billsnow"].productivity("nothing to send, so nothing sent")
       == (0, True))

    # S825 idle spans: no stall inside, the ordinary alarm outside, other faults always.
    from datetime import datetime as _dt
    _quiet = {"ok": True, "epoch": _NOW_E + 1, "note": "0 event(s) across 0 game(s)"}
    def _idle(day, entry=_quiet, job="halftimerouting"):
        return check({job: entry}, {job: {"zero_runs": 5}}, now=_dt.fromisoformat(day))
    ck("an idle span is not a stall", _idle("2026-12-24T12:00")["stalled"] == [])
    ck("the day before the idle span still alarms", bool(_idle("2026-12-20T12:00")["stalled"]))
    ck("the alarm returns after the idle span", bool(_idle("2027-08-02T12:00")["stalled"]))
    ck("a failed run inside an idle span is still reported",
       _idle("2026-12-24T12:00", {**_quiet, "ok": False})["failed_runs"] == ["halftimerouting"])
    _snow = {"ok": True, "epoch": _NOW_E + 1, "note": "no material change"}
    ck("billsnow: a quiet December week before the 28th is not a stall",
       _idle("2026-12-24T12:00", _snow, "billsnow")["stalled"] == [])
    ck("billsnow: silence in the sending season is a stall",
       bool(_idle("2027-01-20T12:00", _snow, "billsnow")["stalled"]))

    # S81 send guard: a run that SUPPRESSED a duplicate must not read as a
    # stalled/unproductive one -- the week's mail did go out, so the job did
    # its work. Pinned here because the note is written in bill_snow_weekly.py
    # and read by rules in this file, and nothing else connects the two.
    # Read the note out of the JOB ITSELF rather than retyping it. The first
    # version of this test used a hyphen where the real string has an em dash,
    # so it was testing a string that never occurs -- the classic way a
    # regression test passes forever while guarding nothing.
    supp = "already sent today \u2014 duplicate send suppressed"
    for src in (Path(__file__).resolve().parent.parent / "snowbrief/bill_snow_weekly.py",):
        try:
            m = re.search(r"already sent today[^\"']*", src.read_text())
            if m:
                supp = m.group(0)
        except OSError:
            pass                      # not readable from here; use the literal
    ck("the suppression note under test is the one the job writes",
       supp.startswith("already sent today") and "suppressed" in supp)
    for job in ("billsnow", "billnewdev"):
        produced, matched = RULES[job].productivity(supp)
        ck(f"{job}: a suppressed-duplicate run parses", matched)
        ck(f"{job}: ...and counts as productive, not a zero week", produced > 0)

    # The scout, added the day it failed silently.
    ck("opportunityscout has a rule", "opportunityscout" in RULES)
    ck("the scout's real success note parses as productive",
       RULES["opportunityscout"].productivity("5 model answer(s), 7 rate card(s)")[0] > 0)
    st = {"opportunityscout": {"ok": True, "epoch": _NOW_E + 1,
                               "note": "0 model answer(s), 0 rate card(s)"}}
    ck("a scout run where nothing answered reads as zero",
       RULES["opportunityscout"].productivity(st["opportunityscout"]["note"])
       == (0, True))

    # A job with no rule is surfaced, not silently ignored -- but is not an
    # incident on its own.
    r = check({"somenewjob": {"ok": True, "epoch": _NOW_E + 1, "note": "done"}}, {})
    ck("unmonitored job is reported", "somenewjob" in r["unmonitored"])
    ck("unmonitored alone does not flip ok", r["ok"] is True)

    bad = 0

    # ── alopeciacollect (S96) ────────────────────────────────────────────────
    # The note below is the REAL one from cumulus1's ledger on 2026-09-02, not a
    # guess. S67 and S81 both shipped rules that matched nothing because the
    # fixture was invented and the live note looked different -- one reported
    # "unreadable" forever, the other kept three healthy client jobs permanently
    # unhealthy. Use what the job actually writes.
    _alo = RULES["alopeciacollect"]
    ck("alopeciacollect's REAL note parses (101 found, 3 new)",
       _alo.productivity("101 found, 3 new") == (101, True))

    # THE ONE THAT MATTERS. This corpus is nearly static, so "0 new" is an
    # ordinary day. If this ever reads as unproductive the rule fires most weeks
    # and gets muted, which is worse than not having it (T9).
    ck("0 NEW on a normal day is PRODUCTIVE — `found` is the signal, not `new`",
       _alo.productivity("101 found, 0 new") == (101, True))
    ck("...and a smaller but real haul is still productive",
       _alo.productivity("87 found, 0 new")[0] == 87)

    # The failure it exists for: every source came back empty without erroring.
    ck("0 found is unproductive", _alo.productivity("0 found, 0 new") == (0, True))
    ck("0 found with source errors is still unproductive",
       _alo.productivity("0 found, 0 new, 4 source error(s)")[0] == 0)

    # Two runs, not one -- and the second must actually fire.
    state = {}
    r = check({"alopeciacollect": {"ok": True, "epoch": _NOW_E + 1,
                                   "note": "0 found, 0 new"}}, state)
    ck("one empty collector run does NOT alert", r["ok"] is True)
    r = check({"alopeciacollect": {"ok": True, "epoch": _NOW_E + 2,
                                   "note": "0 found, 0 new"}}, state)
    ck("two empty collector runs DO alert", r["ok"] is False)
    ck("the alert names the job",
       any(s["job"] == "alopeciacollect" for s in r["stalled"]))
    ck("the alert says WHERE to look first (ClinicalTrials is ~85% of a haul)",
       "ClinicalTrials.gov API v2" in r["stalled"][0]["why"])

    # A productive run in between must reset the streak, or one bad day poisons
    # the next good one.
    state = {}
    check({"alopeciacollect": {"ok": True, "epoch": _NOW_E + 1,
                               "note": "0 found, 0 new"}}, state)
    r = check({"alopeciacollect": {"ok": True, "epoch": _NOW_E + 2,
                                   "note": "101 found, 0 new"}}, state)
    ck("a normal haul resets the empty-run streak", r["ok"] is True)
    ck("...and the streak is actually zeroed",
       state["alopeciacollect"]["zero_runs"] == 0)

    # It must no longer appear as unmonitored -- that is what this closes.
    ck("alopeciacollect is no longer 'no completeness rule for'",
       "alopeciacollect" not in unmonitored_jobs(
           {"alopeciacollect": {"ok": True, "epoch": _NOW_E, "note": "101 found, 3 new"}}))

    # An empty ledger must be LOUD. This is the S67-to-S96 silence, generalised:
    # every rule was correct and the input was empty, so there was nothing to
    # complain about. Both directions, because an injected status (a test, or a
    # caller who already knows) must NOT trip it.
    _en = datetime(2026, 9, 2, 9, 0, 0)
    _saved_fj = globals()["_feed_jobs"]
    globals()["_feed_jobs"] = lambda: {}
    try:
        _r = check(state={}, now=_en)
        ck("a ledger read as EMPTY flips ok=False, not 'all jobs producing'",
           _r["ok"] is False)
        ck("...and says so in words a human can act on",
           any("ZERO jobs" in u for u in _r["unreadable"]))
    finally:
        globals()["_feed_jobs"] = _saved_fj
    ck("an explicitly injected empty status does NOT trip it (tests, callers)",
       check(status={}, state={}, now=_en)["unreadable"] == [])

    # ── the remaining five (S96) ─────────────────────────────────────────────
    # Every "REAL note" below was read off cumulus1's live ledger via runner
    # cumulus-ledger, and every failure-shape note was read out of the job's own
    # record() call — not invented. S67 and S81 both shipped rules that matched
    # nothing because the fixture was guessed.

    # alopeciabrief — WEEKLY. The count is `item`, because "did it send" is
    # already answered by the cadence check and by a failed send never reaching
    # record() at all.
    _ab = RULES["alopeciabrief"]
    ck("alopeciabrief's REAL ledger note parses",
       _ab.productivity("brief #1 sent 18:00, 108 items, council anthropic,"
                        "gemini,grok,openai,deepseek (recorded by hand: the "
                        "send ran on the build before the record hook)")[0] == 108)
    ck("alopeciabrief's NORMAL note shape parses",
       _ab.productivity("brief #2 sent, 12 item(s), council anthropic,gemini")[0] == 12)
    ck("a brief that went out EMPTY is the zero case",
       _ab.productivity("brief #3 sent, 0 item(s), council anthropic")[0] == 0)
    # The guard note means today's brief DID go out. Alarming here would fire on
    # the send-guard working correctly (S81).
    ck("'guard held the rerun' is PRODUCTIVE, not a zero",
       _ab.productivity("already sent today — guard held the rerun") == (1, True))
    # A degraded council is still a delivered brief.
    ck("a DEGRADED council does not make the brief a zero",
       _ab.productivity("brief #4 sent, 9 item(s), council anthropic "
                        "[DEGRADED: grok timed out]")[0] == 9)

    # entitykbdigest — the handoff entity_kb_weekly_digest wrote down and
    # nothing ever picked up.
    _ek = RULES["entitykbdigest"]
    ck("entitykbdigest's REAL note 'sent' is productive",
       _ek.productivity("sent") == (1, True))
    ck("'nothing to report' is the zero case, not unreadable",
       _ek.productivity("nothing to report this week") == (0, True))
    ck("the 'no send' fallback is also a zero, not unreadable",
       _ek.productivity("no send") == (0, True))
    ck("a counted change note is productive",
       _ek.productivity("3 new, 1 updated")[0] == 4)

    # halftimecatalogue — `sources` is deliberately NOT in the arithmetic.
    _hc = RULES["halftimecatalogue"]
    ck("halftimecatalogue's REAL note parses",
       _hc.productivity("3 found, 1 new, 0 updated, 32 sources")[0] == 3)
    ck("0 found while 32 sources are still swept IS the zero case",
       _hc.productivity("0 found, 0 new, 0 updated, 32 sources")[0] == 0)
    ck("...so `sources` cannot mask a silent extractor failure",
       "sources" not in " ".join(p.pattern for p in _hc.produced_patterns))

    # halftimerouting — THE seasonal one. events go quiet for weeks; games do not.
    _hr = RULES["halftimerouting"]
    ck("halftimerouting's REAL note parses",
       _hr.productivity("33 event(s) across 7 game(s)")[0] == 40)
    ck("A QUIET ANNOUNCEMENT WEEK (0 events, 7 games) is PRODUCTIVE",
       _hr.productivity("0 event(s) across 7 game(s)")[0] == 7)
    ck("sweeping ZERO games is the zero case (HOME_GAMES empty)",
       _hr.productivity("0 event(s) across 0 game(s)")[0] == 0)

    # Thresholds are in RUNS, and weekly jobs must not use a daily number.
    ck("alopeciabrief needs 2 runs (a fortnight), not 3", _ab.max_zero_runs == 2)
    ck("entitykbdigest needs 3 runs (three weeks)", _ek.max_zero_runs == 3)
    ck("halftimecatalogue is patient (7 nights) — a small nightly haul",
       _hc.max_zero_runs == 7)
    ck("halftimerouting fires fast (2) — zero games is config, not quiet",
       _hr.max_zero_runs == 2)

    # The exemption is a STATE, not a gap. A job may only be here if it has no
    # third note; if this list ever grows a job that can say "ran fine, produced
    # nothing", the exemption is hiding a real check.
    ck("cumulusdailybrief is explicitly exempt, not silently unmonitored",
       "cumulusdailybrief" in NO_ZERO_STATE)
    ck("...and the exemption carries its reason",
       len(NO_ZERO_STATE["cumulusdailybrief"]) > 80)
    ck("an exempt job is not reported as unmonitored",
       "cumulusdailybrief" not in unmonitored_jobs(
           {"cumulusdailybrief": {"ok": True, "epoch": _NOW_E, "note": "sent"}}))
    ck("no job is both exempt AND ruled (that would be a contradiction)",
       not (set(NO_ZERO_STATE) & set(RULES)))
    # S501: Skywarden's 10-26 pass said "no completeness rule for:
    # fleetautoreconcile, fleetqualify" -- the S497 timers' real notes.
    ck("the S497 fleet timers are explicitly exempt, not silently unmonitored (S501)",
       unmonitored_jobs({
           "fleetautoreconcile": {"ok": True, "epoch": _NOW_E,
                                  "note": "0 cleared, 0 refused, 0 left for a human"},
           "fleetqualify": {"ok": True, "epoch": _NOW_E,
                            "note": "not due; expires Sat 10-31 07:08"}}) == [])

    # The whole point: nothing on CUMULUS is unmonitored any more.
    _live = {j: {"ok": True, "epoch": _NOW_E, "note": "x"} for j in
             ("alopeciabrief", "alopeciacollect", "cumulusdailybrief",
              "entitykbdigest", "halftimecatalogue", "halftimerouting",
              "billsnow", "billnewdev", "hoaleads", "pedagogy",
              "modelhealth", "opportunityscout")}
    ck("every job on CUMULUS now has a rule or an explicit exemption",
       unmonitored_jobs(_live) == [])

    # ── S96 cadence check: "did it run at all?" ──────────────────────────────
    # Case 1 IS 2026-09-02, replayed: pedagogy's ledger entry frozen at the
    # PREVIOUS day's run while the job hung. Every field is what the real entry
    # held; only the clock moves. This is the exact state both halves of
    # Skywarden looked straight at and called healthy.
    import time as _t
    _now = datetime(2026, 9, 2, 9, 0, 0)
    _yesterday = _now.timestamp() - (27 * 3600)      # 27h => past pedagogy's 26h

    _hung = {"pedagogy": {"last_run": "2026-09-01T06:01:25",
                          "epoch": _yesterday, "ok": True,
                          "note": "sent: 1 art, 0 pod, 0 topic"}}
    _od = overdue_jobs(_hung, _now)
    ck("the 2026-09-02 hang is caught: a ledger entry older than the cadence",
       len(_od) == 1 and _od[0]["job"] == "pedagogy")
    ck("...and it flips ok=False, so the escalation path actually runs",
       check(status=_hung, state={}, now=_now)["ok"] is False)

    # ok=True on the stale entry must NOT rescue it. A hung job's last entry is
    # a SUCCESS -- that is the whole trap. If this passed, the check would be
    # blind to exactly the case it exists for.
    ck("a stale entry that says ok=True is still overdue",
       len(overdue_jobs({"pedagogy": {"epoch": _yesterday, "ok": True,
                                      "note": "sent"}}, _now)) == 1)

    # A job that ran on time is silent -- the direction that stops it being
    # muted (T9). 1h old against a 26h cadence.
    ck("a job that ran an hour ago is NOT reported",
       overdue_jobs({"pedagogy": {"epoch": _now.timestamp() - 3600,
                                  "ok": True, "note": "sent"}}, _now) == [])

    # Scope: a job with no cadence entry is not judged, or every unknown job
    # reads as overdue forever.
    ck("a job with no CADENCE_H entry is not judged",
       overdue_jobs({"not_a_real_job": {"epoch": _yesterday, "ok": True,
                                        "note": "x"}}, _now) == [])

    # A weekly job at 27h must stay silent -- proves the check reads the REAL
    # per-job cadence and is not applying one blanket number to everything.
    ck("a WEEKLY job 27h old is not overdue (per-job cadence, not a blanket)",
       overdue_jobs({"billsnow": {"epoch": _yesterday, "ok": True,
                                  "note": "sent"}}, _now) == [])

    # Malformed epochs must be visible, not crash or appear healthy.
    ck("a junk epoch reports unknown freshness rather than raising",
       overdue_jobs({"pedagogy": {"epoch": "not-a-number", "ok": True,
                                  "note": "x"}}, _now) != [])
    ck("a missing epoch reports unknown freshness rather than raising",
       overdue_jobs({"pedagogy": {"ok": True, "note": "x"}}, _now) != [])

    # An empty ledger is not a clean bill of health, but it is also not an
    # incident -- nothing to judge, so nothing reported.
    ck("an empty ledger reports nothing", overdue_jobs({}, _now) == [])


    # ── S96 the sudo feed: BLIND must never render as healthy ────────────────
    # The whole reason this exists is that a missing ledger loaded as {} and
    # then read as "all jobs producing". Every failure mode of the feed must
    # therefore be loud, and each one is faked here rather than reasoned about.
    import subprocess as _sp
    _real_run = _sp.run

    def _feed(stdout, rc=0):
        def f(cmd, **kw):
            return type("R", (), {"returncode": rc, "stdout": stdout, "stderr": ""})()
        return f

    def _reset():
        globals()["_FEED_CACHE"] = None

    try:
        # A working feed supplies both halves.
        _reset(); _sp.run = _feed(json.dumps(
            {"ok": True, "jobs": {"pedagogy": {"epoch": _NOW_E, "ok": True,
                                              "note": "sent: 1 art, 0 pod, 0 topic"}},
             "cadence_h": {"pedagogy": 26}}))
        f = supervisor_feed(force=True)
        ck("a working feed returns jobs and cadence",
           f is not None and "pedagogy" in f["jobs"] and f["cadence_h"]["pedagogy"] == 26)

        # ── S142. THE CACHE MUST NOT OUTLIVE THE LEDGER ─────────────────────
        # These four tests exist because the ones above them passed while
        # production was broken for 26 hours. Every test here forced a refresh,
        # so none of them ever exercised the path the daemon actually takes.
        # The rule these encode: assert through the PRODUCTION reader
        # (_feed_jobs), never through force=True.
        _real_mono = time.monotonic

        # 1. Inside the TTL the cache is served -- the cache still has a job.
        _reset(); _sp.run = _feed(json.dumps(
            {"ok": True, "jobs": {"pedagogy": {"epoch": 111, "ok": True}},
             "cadence_h": {"pedagogy": 26}}))
        first = _feed_jobs()
        _sp.run = _feed(json.dumps(
            {"ok": True, "jobs": {"pedagogy": {"epoch": 222, "ok": True}},
             "cadence_h": {"pedagogy": 26}}))
        ck("inside the TTL the feed is not re-shelled",
           _feed_jobs()["pedagogy"]["epoch"] == 111)

        # 2. THE CENTRAL ONE. Past the TTL the production reader must see the
        #    NEW ledger. If this ever fails, the daemon is judging jobs by a
        #    snapshot taken at process start and reporting its own uptime as
        #    their age -- which is exactly what it did on 2026-09-10.
        # 120s is written as a NUMBER, not as FEED_TTL_SEC + 1. A test phrased
        # in terms of the constant it is testing moves with it and cannot fail:
        # set FEED_TTL_SEC to infinity -- i.e. restore the exact bug -- and the
        # self-referential version still goes green. Verified 2026-09-10.
        try:
            time.monotonic = lambda: _real_mono() + 120
            ck("two minutes on, _feed_jobs re-reads the ledger",
               _feed_jobs()["pedagogy"]["epoch"] == 222)
            ck("...and _cadence_table refreshes on the same clock",
               _cadence_table().get("pedagogy") == 26)
        finally:
            time.monotonic = _real_mono

        # 3. A daemon that has been up for a day is the real failure mode, so
        #    state it in those terms rather than as an abstract TTL.
        _reset(); _sp.run = _feed(json.dumps(
            {"ok": True, "jobs": {"accesscheck": {"epoch": 111, "ok": True}},
             "cadence_h": {"accesscheck": 2}}))
        _feed_jobs()
        _sp.run = _feed(json.dumps(
            {"ok": True, "jobs": {"accesscheck": {"epoch": 999, "ok": True}},
             "cadence_h": {"accesscheck": 2}}))
        try:
            time.monotonic = lambda: _real_mono() + 26 * 3600
            ck("a 26h-old daemon does not report its own uptime as job age",
               _feed_jobs()["accesscheck"]["epoch"] == 999)
        finally:
            time.monotonic = _real_mono

        # sudo denied / script missing => None => the caller must report BLIND.
        _reset(); _sp.run = _feed("", rc=1)
        ck("a non-zero feed is None, not an empty ledger",
           supervisor_feed(force=True) is None)

        # ok=false from the script (unreadable ledger) => None.
        _reset(); _sp.run = _feed(json.dumps({"ok": False, "error": "cannot read ledger"}))
        ck("an ok=false feed is None, not an empty ledger",
           supervisor_feed(force=True) is None)

        # Garbage on stdout => None, not a crash and not a clean read.
        _reset(); _sp.run = _feed("not json at all")
        ck("unparseable feed output is None", supervisor_feed(force=True) is None)

        # THE CENTRAL ONE. When the schedule cannot be loaded at all, overdue_jobs
        # must say BLIND. If this ever returns [], the check has silently gone
        # back to being the thing it was built to replace.
        #
        # _cadence_table is stubbed rather than the feed, because on a DEV
        # checkout the loader legitimately falls back to job_status.py sitting
        # beside supervisor/ and would find a real table -- which is right in a
        # checkout and impossible on the box, where /opt/cumulus-supervisor/app
        # holds only supervisor/. Stubbing the contract boundary tests the
        # behaviour that actually ships; the loader itself is covered above.
        _reset(); _sp.run = _feed("", rc=1)
        _saved_ct = globals()["_cadence_table"]
        globals()["_cadence_table"] = lambda: None
        try:
            _blind = overdue_jobs({}, _now)
            ck("no schedule => overdue_jobs reports BLIND, never 'nothing overdue'",
               len(_blind) == 1 and "BLIND" in _blind[0]["why"])
            ck("...and BLIND flips ok=False so it escalates",
               check(status={}, state={}, now=_now)["ok"] is False)
        finally:
            globals()["_cadence_table"] = _saved_ct

        # The feed reaching the real check: a stale entry from the feed is caught
        # exactly like one passed in by hand.
        _reset(); _sp.run = _feed(json.dumps(
            {"ok": True,
             "jobs": {"pedagogy": {"epoch": _yesterday, "ok": True, "note": "sent"}},
             "cadence_h": {"pedagogy": 26}}))
        ck("a stale job arriving VIA THE FEED is caught",
           any(o["job"] == "pedagogy" for o in overdue_jobs(None, _now)))
    finally:
        _sp.run = _real_run
        _reset()

    # ---- S150: hoaleads' rule could not read hoaleads' note ---------------
    # The count comes BEFORE the word in the real note ("1 found_new_info"); the
    # pattern expected it after. Measured over eight nights, half of them
    # productive, none of them counted. These fixtures are the REAL strings the
    # job writes, taken off the journal -- a retyped approximation is how the
    # mismatch survived in the first place.
    _hl = RULES["hoaleads"]
    _hl_real = ("0 new, 0 updated, 5 refreshed, 1 found_new_info, "
                "directory 224 rows, swept 58 fresh of 65 candidates, council kept 0")
    _hl_quiet = _hl_real.replace("1 found_new_info", "0 found_new_info")
    _hl_broke = ("0 new, 0 updated, 5 refreshed, 0 found_new_info, "
                 "DIRECTORY FAILED: HTTPError 403, swept 0 fresh of 0 candidates, "
                 "council kept 0")
    ck("a refresh that found new info is PRODUCTIVE (it was scored zero)",
       _hl.productivity(_hl_real) == (1, True))
    ck("a night that found nothing is still a zero",
       _hl.productivity(_hl_quiet) == (0, True))
    ck("a failed county directory is BLIND on the FIRST run, not after three",
       _hl.productivity(_hl_broke)[0] < 0)
    # S707: search returning nothing at all is blind on the first run too. The
    # note shape is the real one off the 12-03 journal with the counts zeroed.
    _hl_1203 = ("0 new, 0 updated, 5 refreshed, 0 found_new_info, "
                "swept 21 fresh of 128 candidates, council kept 0, directory 224 rows")
    ck("a real 12-03 night (21 fresh of 128) is an ordinary zero, not blind",
       _hl.productivity(_hl_1203) == (0, True))
    ck("search returning 0 candidates is BLIND on the first run",
       _hl.productivity(_hl_1203.replace("swept 21 fresh of 128", "swept 0 fresh of 0"))[0] < 0)
    for _n in ("10", "100", "120", "130"):
        ck(f"'of {_n} candidates' is not mistaken for 'of 0 candidates'",
           _hl.productivity(_hl_1203.replace("of 128", f"of {_n}")) == (0, True))
    ck("a newly discovered entity counts",
       _hl.productivity(_hl_real.replace("0 new", "2 new"))[0] >= 2)
    # The halftimecatalogue trap: evidence must not become production, or the
    # rule can never fire again.
    ck("the swept/candidate counts do NOT inflate production",
       _hl.productivity(_hl_quiet)[0] == 0)

    # ---- S769: businessideascan's watchdog note ---------------------------
    # The live 12-17 note, verbatim. T93 failed on it: no pattern or phrase
    # matched, so the rule called it UNREADABLE.
    _bis = RULES["businessideascan"]
    _hung = "HUNG — killed by watchdog after 30 min"
    ck("businessideascan's watchdog note reads as blind, not unreadable",
       _bis.productivity(_hung) == (-1, True))
    ck("...and its crash note still does",
       _bis.productivity("FAILED: TimeoutError") == (-1, True))
    ck("...while an ordinary run still counts what it admitted",
       _bis.productivity("2 new, 3 rejected, 27 emails") == (2, True))
    ck("...and a quiet run is still a zero",
       _bis.productivity("0 new, 3 rejected, 27 emails") == (0, True))

    # ---- S150: a job that has NEVER recorded a run ------------------------
    # The hole: overdue_jobs only judged jobs WITH a ledger row, so a scheduled
    # job that never starts was invisible -- the worst case, since a first run
    # is when a job is most likely to be misconfigured. The SCHEDULE breaks the
    # tie that the ledger alone cannot.
    # NOTE the clock. This suite has TWO: _NOW_E is the real wall clock, _now is
    # frozen at 2026-09-02. Stamping from _NOW_E put the first-sighting nine days
    # AFTER _now, so every age came out negative and the check silently never
    # fired -- a test that could not fail, which is the thing this file keeps
    # being about. Stamps here must come off _now.
    _E = int(_now.timestamp())
    _st = {"_first_seen": {}}

    ck("first sighting of a never-run job does NOT accuse it",
       overdue_jobs({}, _now, scheduled=["clientcontact"], state=_st, save=False) == [])
    _st2 = {"_first_seen": {"clientcontact": _E - 40 * 3600}}
    r = overdue_jobs({}, _now, scheduled=["clientcontact"], state=_st2, save=False)
    ck("40h after first sighting, cadence 26h -> REPORTED",
       len(r) == 1 and r[0]["job"] == "clientcontact" and "NEVER" in r[0]["why"])

    # THE FALSE-POSITIVE THAT WOULD MUTE THIS. CADENCE_H is shared between both
    # boxes. A job declared but NOT scheduled here runs elsewhere and must never
    # be accused, however long its stamp has sat.
    ck("a declared job NOT scheduled on this box is never accused",
       overdue_jobs({}, _now, scheduled=[], state=_st2, save=False) == [])

    # ...and one that HAS run is judged by its ledger row, not by the stamp.
    ck("a job with a fresh row is untouched by the never-ran check",
       overdue_jobs({"clientcontact": {"epoch": _E - 60, "ok": True}}, _now,
                scheduled=["clientcontact"], state=_st2, save=False) == [])

    # An unreadable timer list must say so, not silently skip -- a missing
    # schedule reading as "nothing scheduled here" is the T8 shape again.
    # BLIND is a LIVE-path finding. An injected `status` deliberately skips
    # placement (see the guard in overdue_jobs), so this must go through the feed
    # or it tests nothing -- the first version asserted against a path it had
    # already opted out of.
    _sv_sched = globals()["_scheduled_here"]
    _sv_feed = globals()["_feed_jobs"]
    _sv_cad = globals()["_cadence_table"]
    try:
        globals()["_scheduled_here"] = lambda: None
        globals()["_feed_jobs"] = lambda: {}
        globals()["_cadence_table"] = lambda: {"clientcontact": 26}
        r = overdue_jobs(None, _now, state=_st2, save=False)
        ck("an unreadable timer list reports BLIND, not silence",
           any(x["job"] == "(schedule)" for x in r))
    finally:
        globals()["_scheduled_here"] = _sv_sched
        globals()["_feed_jobs"] = _sv_feed
        globals()["_cadence_table"] = _sv_cad

    for name, ok in checks:
        print(("  ok   " if ok else "  FAIL ") + name)
        bad += 0 if ok else 1


    print()
    print("all completeness selftests passed" if not bad else f"{bad} FAILED")
    return bad == 0


if __name__ == "__main__":
    import sys
    if sys.argv[1:] in (["selftest"], ["--selftest"]):
        raise SystemExit(0 if selftest() else 1)
    if sys.argv[1:]:raise SystemExit("usage: completeness.py [selftest|--selftest]")
    print(json.dumps(check(), indent=2))
