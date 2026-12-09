"""S724 (Buddy 12-08, "Yes, do all of them"): stop recurring morning-brief warnings
at their source. Each test fails on the code before S724. No live files are touched."""
import json
import unittest

import foundation_renewal_auto as fa
import job_status as j


def reviewer_from(verdicts, recheck=("pass", "pass")):
    """First calls return verdicts in order; re-check calls (objection=...) use recheck."""
    calls = {"n": 0, "re": 0}

    def review(rule, case, objection=None):
        if objection:
            v = recheck[calls["re"]]
            calls["re"] += 1
        else:
            v = verdicts[calls["n"]]
            calls["n"] += 1
        return {"verdict": v, "issue_type": "none" if v == "pass" else "other", "reason": "synthetic reason"}
    review.calls = calls
    return review


class LoneObjection(unittest.TestCase):
    cases = ["c1", "c2", "c3"]

    def test_single_fail_cleared_when_both_rechecks_pass(self):
        results = [{"verdict": v} for v in ("pass", "pass", "fail", "pass", "pass", "pass")]
        cleared, rechecks = fa.lone_objection_cleared(results, self.cases, reviewer_from([]))
        self.assertTrue(cleared)
        self.assertEqual(len(rechecks), len(fa.REVIEW_PROMPTS))

    def test_one_recheck_fail_still_holds(self):
        results = [{"verdict": v} for v in ("pass", "pass", "fail", "pass", "pass", "pass")]
        self.assertFalse(fa.lone_objection_cleared(results, self.cases, reviewer_from([], ("pass", "fail")))[0])

    def test_two_fails_or_unsure_are_not_rechecked(self):
        rev = reviewer_from([])
        for votes in (("fail", "pass", "fail", "pass", "pass", "pass"),
                      ("unsure", "pass", "fail", "pass", "pass", "pass")):
            self.assertEqual(fa.lone_objection_cleared([{"verdict": v} for v in votes], self.cases, rev), (False, []))
        self.assertEqual(rev.calls["re"], 0)

    def test_reviewer_without_recheck_support_holds(self):
        results = [{"verdict": v} for v in ("pass", "fail", "pass", "pass", "pass", "pass")]
        self.assertFalse(fa.lone_objection_cleared(results, self.cases, lambda _r, _c: {"verdict": "pass"})[0])

    def test_recheck_prompt_keeps_prior_and_objection(self):
        case = "H\nREVIEW EVIDENCE (JSON): " + json.dumps({"NEW": "x", "PRIOR": "approved-y"})
        seen = {}
        orig = fa.local_review
        fa.local_review = lambda payload: seen.update(payload) or {"answer": {}}
        try:
            try:
                fa.model_review(fa.REVIEW_PROMPTS[1], case, local=True, objection="other: style")
            except Exception:
                pass
            self.assertIn("approved-y", seen["prompt"])
            self.assertIn("OBJECTION: other: style", seen["prompt"])
            self.assertEqual(seen["reviewer"], "gpt-oss")
        finally:
            fa.local_review = orig


class AnswerRenewal(unittest.TestCase):
    NOW = 1_000_000.0

    def state(self, **kw):
        rows = [{"case": "a", "passed": True, "system": "S", "user": "{}", "raw": "{}"},
                {"case": "b", "passed": True, "system": "S", "user": "{}", "raw": "{}"}]
        st = {"active": True, "expiry": self.NOW + 20 * 3600, "drift": False, "contract": "C",
              "providers": ["ollama", "openai"],
              "evidence": {p: {"contract_sha256": "C", "rows": rows, "completed": self.NOW - 3600}
                           for p in ("ollama", "openai")}}
        st.update(kw)
        return st

    def runner(self, st):
        calls = []

        def run(host, args):
            calls.append((host, args))
            return json.dumps(st) if args[0] == "-c" else "Installed"
        return run, calls

    def test_due_and_all_pass_installs(self):
        run, calls = self.runner(self.state())
        status, audit = fa.answer_renewal("cumulus", reviewer_from(["pass"] * 8), now=self.NOW, _run=run)
        self.assertEqual(status, "renewed")
        self.assertEqual(calls[-1], ("cumulus", ["answer_workflow_eval.py", "install", "ollama", "openai"]))

    def test_not_due_does_nothing(self):
        run, calls = self.runner(self.state(expiry=self.NOW + 72 * 3600))
        self.assertEqual(fa.answer_renewal("cirrus", reviewer_from([]), now=self.NOW, _run=run)[0], "current")
        self.assertEqual(len(calls), 1)

    def test_failed_fixture_or_stale_evidence_holds(self):
        st = self.state()
        st["evidence"]["openai"] = dict(st["evidence"]["openai"], completed=self.NOW - 21 * 3600)
        run, calls = self.runner(st)
        self.assertEqual(fa.answer_renewal("cirrus", reviewer_from(["pass"] * 8), now=self.NOW, _run=run)[0], "held")
        self.assertFalse(any(a[:2] == ["answer_workflow_eval.py", "install"] for _h, a in calls))

    def test_two_failing_votes_hold_and_lone_one_is_rechecked(self):
        run, calls = self.runner(self.state())
        held = fa.answer_renewal("cirrus", reviewer_from(["fail", "fail"] + ["pass"] * 6), now=self.NOW, _run=run)
        self.assertEqual(held[0], "held")
        run, calls = self.runner(self.state())
        ok = fa.answer_renewal("cirrus", reviewer_from(["fail"] + ["pass"] * 7), now=self.NOW, _run=run)
        self.assertEqual(ok[0], "renewed")

    def test_dry_run_never_installs(self):
        run, calls = self.runner(self.state())
        self.assertEqual(fa.answer_renewal("cirrus", reviewer_from(["pass"] * 8), apply=False,
                                           now=self.NOW, _run=run)[0], "renewable")
        self.assertEqual(len(calls), 1)


class BuilderRows(unittest.TestCase):
    def test_completed_packet_is_neutral_until_the_auto_review(self):
        rec = {"ok": False, "epoch": 100, "last_run": "synthetic",
               "note": "completed_review; answer workflow renewal needs review; ran 9 fixtures"}
        for name in ("foundationrenewal", "foundationrenewalcumulus"):
            line, good = j._row(name, 24, rec, 101)
            self.assertIsNone(good)
            self.assertNotIn("REVIEW NEEDED", line)

    def test_auto_review_still_warns(self):
        rec = {"ok": False, "epoch": 100, "last_run": "synthetic",
               "note": "reviewed=3 renewed=2 held=1 evidence_pending=0 packets=2"}
        self.assertFalse(j._row("foundationrenewalauto", 24, rec, 101)[1])


if __name__ == "__main__":
    unittest.main()


class FixedCaseMarksJobHandled(unittest.TestCase):
    def test_cirrus_job_is_acknowledged(self):
        import telewarden as tw
        from unittest.mock import patch
        with patch.object(j, "acknowledge", return_value=True) as ack:
            ok = tw.mark_job_handled({"job": "jobs_check", "title": "⚠️ stratusreview: 2026-12-01 FAILED — x"}, "re-ran", "tw-1")
        self.assertTrue(ok)
        self.assertEqual(ack.call_args[0][0], "stratusreview")
        self.assertIn("tw-1", ack.call_args[0][1])

    def test_cumulus_job_goes_over_ssh(self):
        import telewarden as tw
        seen = []

        class R:
            returncode = 0
        ok = tw.mark_job_handled({"job": "jobs_check", "title": "⚠️ alopeciabrief (CUMULUS): 2026-11-13T07:01 FAILED"},
                                 "fixed it", "tw-2", run=lambda a, **k: seen.append(a) or R())
        self.assertTrue(ok)
        self.assertEqual(seen[0][3], "cumulus1")
        self.assertIn("--handled alopeciabrief", seen[0][4])

    def test_private_case_uses_its_ledger_job_name(self):
        import telewarden as tw
        from unittest.mock import patch
        with patch.object(j, "acknowledge", return_value=True) as ack:
            ok = tw.mark_job_handled({"job": "personalopinion", "title": "personalopinion: warning (text kept on the host)"},
                                     "fix deployed", "tw-p")
        self.assertTrue(ok)
        self.assertEqual(ack.call_args[0][0], "personalopinion")
        self.assertFalse(tw.mark_job_handled({"job": "immaculate_agent", "title": "x"}, "n", "tw-q",
                                             run=lambda *a, **k: self.fail("no call")))

    def test_other_titles_are_left_alone(self):
        import telewarden as tw
        self.assertFalse(tw.mark_job_handled({"job": "model_health", "title": "empty replies: 1 PAID reply"}, "n", "tw-3",
                                             run=lambda *a, **k: self.fail("no call")))

    def test_set_status_fixed_always_offers_the_case(self):
        import os, tempfile
        import telewarden as tw
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"TELEWARDEN_DIR": d}), \
                patch.object(tw, "mark_job_handled", return_value=True) as mark:
            cases = {"tw-a": {"id": "tw-a", "status": "new", "job": "jobs_check", "history": [],
                              "title": "⚠️ x: FAILED"},
                     "tw-b": {"id": "tw-b", "status": "new", "job": "model_health", "history": [], "title": "y"}}
            tw._save("cases.json", cases)
            tw.set_status("tw-a", "fixed", "n", commit="none", undo="none")
            tw.set_status("tw-b", "fixed", "n", commit="none", undo="none")
        self.assertEqual([c[0][2] for c in mark.call_args_list], ["tw-a", "tw-b"])
