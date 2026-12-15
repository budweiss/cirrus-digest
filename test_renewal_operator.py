"""Tests for renewal_operator.py (S750, renewal plan step 6). Temp folders only (T32)."""
import fcntl
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import foundation_renewal_auto as fra
import renewal_operator as op


class OperatorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.record = {"id": "anthropic", "approved": True, "expires_at": time.time() + 3600}
        self.reg = {"projects": {"foundation:test": {"evaluations": [self.record]}}}
        self.packet = self.make_packet("foundation:test", hours_old=2)

    def make_packet(self, route, hours_old, root=None):
        made = datetime.fromtimestamp(time.time() - hours_old * 3600, ZoneInfo("America/New_York"))
        packet = (root or self.root) / ("renewal-%s-cumulus" % made.strftime("%Y%m%d-%H%M"))
        packet.mkdir()
        sha = fra.record_sha(self.record)
        key = {"route": route, "field": "evaluations", "index": 0}
        (packet / "decisions.json").write_text(json.dumps({"host": "cumulus", "hoa": [], "records": [dict(
            key, provider="anthropic", approved=None, rationale="", reviewed_fixtures=["test-fixture"],
            evidence_file="run-anthropic.json")]}))
        (packet / "manifest-cumulus.json").write_text(json.dumps([dict(
            key, fixture_id="test-fixture", old_record_sha256=sha)]))
        (packet / "PACKET.txt").write_text(
            "# %s  evaluations[0]  anthropic / model\n"
            "--- case synthetic | shape=True identity=True finish=end_turn err=None\n"
            "INPUT: evidence\nNEW: answer\nPRIOR: answer\n" % route)
        (packet / "run-anthropic.json").write_text(json.dumps([dict(
            key, fixture_id="test-fixture", user="complete evidence", system="Do not invent sources",
            response="answer", health={"healthy": True}, old_record_sha256=sha)]))
        (packet / "review-priors.json").write_text(json.dumps([dict(
            key, fixture_id="test-fixture", record_sha256=sha, prior="prior answer")]))
        (packet / "auto-review-20261215101500.json").write_text(json.dumps({"host": "cumulus", "details": [
            {"record": [route, "evaluations", 0], "status": "evidence_review_pending", "record_sha256": sha}]}))
        return packet

    def spec(self, **change):
        row = {"host": "cumulus", "record": ["foundation:test", "evaluations", 0], "assessment": "clear",
               "rationale": "Read the case in full; the answer follows the instructions.",
               "all_requirements_checked": True,
               "checks": [{"SYSTEM_INSTRUCTIONS": "Do not invent sources", "INPUT": "complete evidence",
                           "NEW": "answer", "explanation": "Synthetic."}]}
        row.update(change)
        return [row]

    def build(self, spec, by="Claude operator test"):
        packets = {"cumulus": op.packet_for("cumulus", self.root), "cirrus": None}
        return packets, op.build(spec, by, packets, {"cumulus": self.reg})

    def test_fresh_packet_and_its_pending_records(self):
        self.assertEqual(op.packet_for("cumulus", self.root), self.packet)
        self.assertIsNone(op.packet_for("cirrus", self.root))
        self.assertEqual(op.pending(self.packet), [("foundation:test", "evaluations", 0)])

    def test_list_waits_for_a_running_review_and_names_an_unreviewed_packet(self):
        with patch.object(fra, "EVROOT", self.root), \
             patch.object(op, "packet_for", side_effect=lambda h, r=None: self.packet if h == "cumulus" else None), \
             patch("builtins.print") as out:
            with (self.root / "foundation-renewal-auto.lock").open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                self.assertTrue(op.review_running())
                self.assertEqual(op.main(["list"]), 3)
            self.assertFalse(op.review_running())
            for audit in self.packet.glob("auto-review-*.json"):
                audit.unlink()
            self.assertEqual(op.main(["list"]), 0)
        printed = [str(c.args[0]) for c in out.call_args_list]
        self.assertIn("still running", printed[0])
        self.assertIn("has no automatic review yet", printed[1])

    def test_stale_packet_is_not_offered(self):
        self.packet.rename(self.root / "renewal-20261201-0441-cumulus")
        self.assertIsNone(op.packet_for("cumulus", self.root))

    def test_valid_clear_row_passes_evidence_check(self):
        packets, built = self.build(self.spec())
        row, = built["cumulus"]
        self.assertEqual((row["authority"], row["reviewer"], row["record_sha256"]),
                         ("operator-evidence-review", "Claude operator test", fra.record_sha(self.record)))
        op.verify(packets["cumulus"], built["cumulus"], self.reg)   # no exception
        self.assertFalse((self.packet / "independent-evidence.json").exists())

    def protected_packet(self):
        root = self.root / "protected"
        root.mkdir()
        self.reg["projects"]["foundation:alopecia-brief"] = {"evaluations": [self.record]}
        return self.make_packet("foundation:alopecia-brief", 2, root)

    def test_protected_record_is_refused_even_when_pending(self):
        packet = self.protected_packet()
        self.assertEqual(op.pending(packet), [("foundation:alopecia-brief", "evaluations", 0)])
        with self.assertRaisesRegex(ValueError, "protected route"):
            op.build(self.spec(record=["foundation:alopecia-brief", "evaluations", 0]), "Claude operator test",
                     {"cumulus": packet, "cirrus": None}, {"cumulus": self.reg})
        with patch.object(op, "packet_for", return_value=packet), patch("builtins.print") as out:
            self.assertEqual(op.main(["show", "cumulus", "foundation:alopecia-brief", "evaluations", "0"]), 1)
            self.assertEqual(op.main(["grep", "cumulus", "foundation:alopecia-brief", "evaluations", "0",
                                      "0", "NEW", "."]), 1)
            self.assertEqual(op.main(["list"]), 0)
        printed = "\n".join(str(c.args[0]) for c in out.call_args_list)
        self.assertIn("foundation:alopecia-brief evaluations[0]: protected, left for Buddy", printed)
        self.assertNotIn("answer", printed)          # no case text from a protected record

    def test_private_workflow_input_is_protected_whatever_the_route(self):
        run = self.packet / "run-anthropic.json"
        rows = json.loads(run.read_text())
        rows[0]["private_workflow_input"] = "owned-reviewer-only context"
        run.write_text(json.dumps(rows))
        key = ("foundation:test", "evaluations", 0)
        self.assertFalse(op.protected(key[0]))
        self.assertTrue(op.off_limits(self.packet, key))
        with self.assertRaisesRegex(ValueError, "private workflow input"):
            self.build(self.spec())
        with patch.object(op, "packet_for", side_effect=lambda h, r=None: self.packet if h == "cumulus" else None), \
             patch("builtins.print") as out:
            self.assertEqual(op.main(["show", "cumulus", "foundation:test", "evaluations", "0", "0", "INPUT"]), 1)
            self.assertEqual(op.main(["grep", "cumulus", "foundation:test", "evaluations", "0", "0", "INPUT", "."]), 1)
            self.assertEqual(op.main(["list"]), 0)
        printed = "\n".join(str(c.args[0]) for c in out.call_args_list)
        self.assertIn("foundation:test evaluations[0]: protected, left for Buddy", printed)
        self.assertNotIn("owned-reviewer-only", printed)
        del rows[0]["private_workflow_input"]
        rows[0]["private_workflow_version"] = "public-generation-private-review-v1"
        run.write_text(json.dumps(rows))
        self.assertTrue(op.private_evidence(self.packet, key))   # the version marker alone counts
        run.unlink()                                        # unreadable evidence fails closed
        self.assertTrue(op.private_evidence(self.packet, key))

    def test_refusals(self):
        bad = {
            "not pending": self.spec(record=["foundation:test", "evaluations", 1]),
            "no assessment": self.spec(assessment="pass"),
            "no rationale": self.spec(rationale=" "),
            "not all checked": self.spec(all_requirements_checked=False),
            "wrong host": self.spec(host="nimbus"),
            "twice": self.spec() + self.spec(),
            "empty": [],
        }
        for name, spec in bad.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.build(spec)
        for by in ("", "qwen", "gpt-oss"):
            with self.subTest(by=by), self.assertRaises(ValueError):
                self.build(self.spec(), by=by)

    def test_quote_missing_from_the_case_is_refused(self):
        spec = self.spec()
        spec[0]["checks"][0]["NEW"] = "an answer the model never gave"
        packets, built = self.build(spec)
        with self.assertRaises(ValueError):
            op.verify(packets["cumulus"], built["cumulus"], self.reg)
        packets, built = self.build(self.spec(checks=[]))      # one check per case is required
        with self.assertRaises(ValueError):
            op.verify(packets["cumulus"], built["cumulus"], self.reg)

    def test_existing_operator_row_is_never_replaced(self):
        (self.packet / "independent-evidence.json").write_text(json.dumps([{"record": ["foundation:test", "evaluations", 0]}]))
        packets, built = self.build(self.spec())
        with self.assertRaisesRegex(ValueError, "already has an operator row"):
            op.verify(packets["cumulus"], built["cumulus"], self.reg)

    def test_apply_writes_evidence_then_reruns_the_review_under_its_lock(self):
        packets, built = self.build(self.spec())
        result = {"reviewed": 1, "renewed": 1, "held": 0, "pending": 0, "packets": 1, "changed": 0,
                  "alerts": [], "new_cases": []}
        seen = {}

        def run_once(reviewer, apply):
            seen["evidence"] = json.loads((self.packet / "independent-evidence.json").read_text())
            with (self.root / "foundation-renewal-auto.lock").open("a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen["lock"] = False
                except BlockingIOError:
                    seen["lock"] = True               # held by apply for the whole rerun
            seen["vote"] = reviewer("rule", "case")["verdict"]
            return result
        log = self.root / "operator-log.jsonl"
        with patch.object(fra, "EVROOT", self.root), patch.object(fra, "run_once", side_effect=run_once), \
             patch("job_status.record") as record, patch.object(fra.renewal, "notify") as notify:
            note = op.apply(packets, built, {"cumulus": self.reg}, log=log)
        self.assertEqual(note, "reviewed=1 renewed=1 held=0 evidence_pending=0 packets=1")
        self.assertEqual([r["assessment"] for r in seen["evidence"]], ["clear"])
        self.assertTrue(seen["lock"])
        self.assertEqual(seen["vote"], "unsure")          # the rerun never passes a case itself
        record.assert_called_once_with("foundationrenewalauto", True, note)
        notify.assert_not_called()
        result.update(alerts=["Renewal human needed: x"], new_cases=["Renewal record y needs attention"])
        (self.packet / "independent-evidence.json").unlink()
        with patch.object(fra, "EVROOT", self.root), patch.object(fra, "run_once", return_value=result), \
             patch("job_status.record"), patch.object(fra.renewal, "notify") as notify:
            op.apply(packets, built, {"cumulus": self.reg}, log=log)
        self.assertEqual([c.args[0] for c in notify.call_args_list],
                         ["Renewal record y needs attention", "Renewal human needed: x"])
        self.assertEqual(oct((self.packet / "independent-evidence.json").stat().st_mode & 0o777), "0o600")
        line = json.loads(log.read_text().splitlines()[0])
        self.assertEqual((line["record"], line["assessment"], line["by"]),
                         (["foundation:test", "evaluations", 0], "clear", "Claude operator test"))
        self.assertNotIn("rationale", line)

    def test_apply_writes_nothing_when_any_row_fails(self):
        spec = self.spec()
        spec[0]["checks"][0]["INPUT"] = "not in the case"
        packets, built = self.build(spec)
        with patch.object(fra, "EVROOT", self.root), patch.object(fra, "run_once") as run_once:
            with self.assertRaises(ValueError):
                op.apply(packets, built, {"cumulus": self.reg}, log=self.root / "log.jsonl")
        run_once.assert_not_called()
        self.assertFalse((self.packet / "independent-evidence.json").exists())

    def test_show_reads_a_pending_record(self):
        with patch.object(op, "packet_for", return_value=self.packet), patch("builtins.print") as out:
            self.assertEqual(op.main(["show", "cumulus", "foundation:test", "evaluations", "0"]), 0)
            self.assertEqual(op.main(["show", "cumulus", "foundation:test", "evaluations", "0", "0", "NEW"]), 0)
        self.assertEqual(out.call_args_list[-1].args[0], "answer")


if __name__ == "__main__":
    unittest.main()
