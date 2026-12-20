"""Synthetic fixtures only. No real packets, model requests, or notifications."""
import json
from pathlib import Path
import tempfile
import unittest

import alopecia_synthesis as synthesis
import foundation_renewal as renewal
import maintenance_review as auto


class Maintenance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user = ("Write this week's synthesis, dated 2026-11-30.\n"
                     "Items shown: 3.\nKnowledge-base blocks: K1, K2, K3, K4, K5.")
        self.raw = synthesis._good_answer("2026-12-19")
        self.row = {"record": ["fixture", "evaluations", 1], "record_sha256": "bound",
                    "case_sha256": ["first", "second"], "status": "evidence_review_pending",
                    "reviews": [{"verdict": "fail", "reason": "synthetic objection"}],
                    "verdicts": ["fail"], "issues": ["unsupported_claim"]}
        self.stub = dict(self.row, reviews=[{"verdict": "unsure"}], verdicts=["unsure"])
        (self.root / "auto-review-01.json").write_text(json.dumps({"details": [self.row]}))

    def test_only_the_display_heading_changes(self):
        text = self.raw.replace("Nothing changed", "On 2026-12-19 nothing changed")
        out = renewal.synthesis_heading(text, self.user)
        self.assertEqual(out.splitlines()[0], "Synthesis date: 2026-11-30")
        self.assertEqual(out.partition("\n")[2], text.partition("\n")[2])
        md = synthesis.assemble(text, {}, [], [], [], "2026-11-30", "", 1, [], (0, 0))
        self.assertIn("_" + out.splitlines()[0] + "._", md)
        self.assertIn(out.partition("\n")[2].strip(), md)

    def test_invalid_citations_and_ambiguous_headings_untouched(self):
        for text in (self.raw.replace("[1]", "[999]"), self.raw.replace("2026-12-19", "2026-12-19 extra"), ""):
            self.assertEqual(renewal.synthesis_heading(text, self.user), text)
        self.assertEqual(renewal.synthesis_heading(self.raw, "no date"), self.raw)

    def test_display_only_no_reuse_as_approval(self):
        (self.root / "auto-review-02.json").write_text(json.dumps({"evidence_only": True, "details": [self.stub]}))
        row, = auto.audit_details(self.root, [self.stub])
        self.assertEqual(row["review_source"], "auto-review-01.json")
        self.assertEqual(row["verdicts"], ["fail"])
        self.assertEqual(row["status"], "evidence_review_pending")
        self.assertEqual(self.stub["verdicts"], ["unsure"])

    def test_private_followup_keeps_audits_intact(self):
        audit = self.root / "auto-review-02.json"
        audit.write_text(json.dumps({"details": [self.stub]}))
        before = audit.read_bytes()
        auto.save_followup_view(self.root, audit)
        view = self.root / "followup-review.json"
        self.assertEqual(view.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(view.read_text())["details"][0]["verdicts"], ["fail"])
        self.assertEqual(before, audit.read_bytes())

    def test_changed_record_or_cases_never_reuse_findings(self):
        for change in (dict(record_sha256="other"), dict(case_sha256=["second", "first"]),
                       dict(record=["fixture","evaluations",2])):
            row, = auto.audit_details(self.root, [dict(self.stub, **change)])
            self.assertEqual(row["reviews"], [])
            self.assertEqual(row["review_source"], "no matching review")

    def test_summary_never_copies_free_text(self):
        def render(note, status):
            (self.root / "jobs-status.json").write_text(json.dumps({"foundationrenewalauto": {"note": note}}))
            (self.root / "cloudflared-update.json").write_text(json.dumps(dict(
                channel="signed", result=status, running="2026.12.2", detail="untrusted")))
            return " ".join(auto.maintenance_lines(self.root))
        text = render("reviewed=6 renewed=2 held=1 evidence_pending=1 packets=2", "upgraded")
        self.assertIn("renewed 2", text)
        self.assertIn("2026.12.2", text)
        self.assertNotIn("untrusted", text)
        self.assertEqual(render("untrusted", "untrusted"), "")
        self.assertIn("needs review", render("untrusted", "probe-failed"))
