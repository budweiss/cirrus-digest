"""CIRRUS morning brief: operational scenarios for compose() (S348, O03).

Scratch only. HOME points at a TemporaryDirectory before the module is imported
(it reads config and credentials at import), `runtime_config` is stubbed, the
pending/builds files are real temp files, and the job ledger, stall check, Time
Machine, digest and attention sources are fixed per scenario. Every send path
fails the test if touched: compose() must never deliver anything.
"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

# Import a private copy with synthetic config; restore HOME, paths and modules.
# Discovery must not replace runtime_config for every later test (S714).
import importlib.util
import runtime_config
import job_status as real_job_status
import client_watch
import telewarden

with tempfile.TemporaryDirectory(prefix="mb-home-") as home:
    cfg = Path(home) / "projects/cirrus-digest/config"
    cfg.mkdir(parents=True)
    (cfg / "credentials.json").write_text("{}")
    spec = importlib.util.spec_from_file_location(
        "morning_brief_scenarios_subject", Path(__file__).with_name("morning_brief.py"))
    mb = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, HOME=home), patch.object(sys, "path", list(sys.path)), \
            patch.object(runtime_config, "load_sources", return_value={
                "digest": {"output_dir": str(Path(home) / "out"),
                           "log_dir": str(Path(home) / "logs")}}):
        spec.loader.exec_module(mb)


def _no_send(*a, **k):
    raise AssertionError("compose() must never send")


class MorningBriefScenarios(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="mb-")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        p = patch.object(telewarden, "brief_lines", return_value=([], []))
        p.start(); self.addCleanup(p.stop)
        self.pending = self.tmp / "pending_approvals.json"
        self.builds = self.tmp / "builds.json"
        self.pending.write_text("[]")
        self.builds.write_text("[]")
        self.ledger = types.ModuleType("job_status")
        self.ledger.summarize = lambda: (["✅ intake: ran 06:00"], True)
        for target, value in (
                ("PENDING_FILE", self.pending), ("BUILDS_FILE", self.builds),
                ("gather_digest", lambda: {"dated_today": True, "line": "Digest: 12 items", "notable": []}),
                ("gather_actions", lambda: {"actions": [], "notes": []}),
                ("gather_attention", lambda: []),
                ("gather_timemachine", lambda: ("Time Machine: last backup 2h ago", True)),
                ("gather_stalls", lambda: (["- ✅ nothing stalled (3 signals checked)"], True)),
                ("send_all", _no_send), ("send_telegram", _no_send)):
            p = patch.object(mb, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict(sys.modules, {"job_status": self.ledger})
        p.start()
        self.addCleanup(p.stop)
        # S502: the Switchboard shadow input is a scratch ledger, never the live one.
        self.changes = self.tmp / "self-changes.jsonl"
        self.write_changes({"event": "user-intake"})
        p = patch.object(client_watch, "LEDGER", self.changes)
        p.start()
        self.addCleanup(p.stop)
        # S539: the request-ticket input is an absent scratch queue, never the live one.
        p = patch.object(client_watch, "TICKETS", self.tmp / "ticket-queue.jsonl")
        p.start()
        self.addCleanup(p.stop)

    def write_changes(self, *rows):
        from datetime import datetime
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.changes.write_text("".join(json.dumps(dict(r, ts=now)) + "\n" for r in rows))

    def test_switchboard_shadow_failure_is_attention(self):
        self.write_changes({"event": "auto-answered", "switchboard_shadow": "logged"},
                           {"event": "auto-answered", "switchboard_shadow": "error:OSError"})
        body = self.body()
        self.assertIn("⚠️ Needs a look", body)
        self.assertIn("- Switchboard shadow NOT recorded for 1 delivered reply(s) (error:OSError)", body)
        self.write_changes({"event": "auto-answered", "switchboard_shadow": "logged"})
        self.assertIn("✅ CIRRUS healthy", self.body())

    def test_untriaged_request_ticket_is_attention(self):
        q = self.tmp / "ticket-queue.jsonl"
        q.write_text(json.dumps({"id": "ticket-x", "origin": "user-intake", "status": "queued",
                                 "requester": "buddy", "title": "PRIVATE",
                                 "created": "2026-01-01 09:00:00"}) + "\n")
        body = self.body()
        self.assertIn("⚠️ Needs a look", body)
        self.assertIn("ticket-x (buddy,", body)
        self.assertNotIn("PRIVATE", body)
        q.write_text(q.read_text().replace('"queued"', '"resolved"'))
        self.assertIn("✅ CIRRUS healthy", self.body())

    def body(self):
        subject, body = mb.compose()
        self.assertIn("CIRRUS Morning Brief", subject)
        return body

    def test_healthy_all_sources_read(self):
        body = self.body()
        self.assertIn("✅ CIRRUS healthy", body)
        self.assertIn("None — /accept queue is clear", body)
        self.assertIn("**Next:** Nothing needs you this morning.", body)
        self.assertIn("✅ intake: ran 06:00", body)

    def test_unreadable_pending_is_unknown_not_clear(self):
        for label, content in (("missing", None), ("corrupt", "{not json"),
                               ("not a list", '{"pending": []}'), ("non-object row", '["x"]')):
            with self.subTest(label):
                if content is None:
                    self.pending.unlink(missing_ok=True)
                else:
                    self.pending.write_text(content)
                body = self.body()
                self.assertNotIn("queue is clear", body)
                self.assertIn("UNKNOWN — pending_approvals.json could not be read", body)
                self.assertIn("**Pending decisions (?)**", body)
                self.assertIn("⚠️ Needs a look", body)
                self.assertIn("/accept queue state UNKNOWN", body)
                self.assertIn("**Next:** Check the attention flag(s) above.", body)

    def test_unreadable_builds_is_unknown_not_nothing_awaiting(self):
        for content in (None, "[1, 2]"):
            with self.subTest(content=content):
                if content is None:
                    self.builds.unlink(missing_ok=True)
                else:
                    self.builds.write_text(content)
                body = self.body()
                self.assertIn("builds awaiting ship/discard UNKNOWN", body)
                self.assertIn("⚠️ Needs a look", body)
                self.assertNotIn("Nothing needs you", body)

    def test_unreadable_job_ledger_is_unknown_not_absent(self):
        def boom():
            raise OSError("ledger unreadable")
        self.ledger.summarize = boom
        body = self.body()
        self.assertIn("**Scheduled jobs**", body)
        self.assertIn("job ledger could not be read — scheduled-job status UNKNOWN", body)
        self.assertIn("⚠️ Needs a look", body)

    def test_real_pending_and_awaiting_items_are_reported_with_the_right_action(self):
        self.pending.write_text(json.dumps([
            {"type": "TEST_GAP", "status": "pending", "detail": "fleet_queue.py has no selftest"},
            {"type": "NOTE", "status": "done", "detail": "old"}]))
        self.builds.write_text(json.dumps([
            {"id": "prop-1", "status": "awaiting-confirm", "summary": "built and approved"},
            {"id": "prop-2", "status": "blocked"}]))
        body = self.body()
        self.assertIn("**Pending decisions (1)**", body)
        self.assertIn("TEST_GAP: fleet_queue.py has no selftest", body)
        self.assertIn("Awaiting your ship/discard (1)", body)
        self.assertIn("prop-1: built and approved", body)
        self.assertIn("**Next:** Ship or discard 1 built Dev-Loop item(s)", body)
        self.assertNotIn("prop-2", body)

    def test_stall_check_failure_is_reported_but_not_folded_into_the_verdict(self):
        # S74 design, preserved: a stall line reports, it does not turn the header red.
        with patch.object(mb, "gather_stalls", lambda: (["- ⚠️ stall check could not run (boom)"], False)):
            body = self.body()
        self.assertIn("- ⚠️ stall check could not run (boom)", body)
        self.assertIn("✅ CIRRUS healthy", body)

    def real_ledger(self, rows, paused=(), node="CUMULUS", fetch=None):
        """The REAL job_status.summarize over a temp ledger (no live file, no SSH)."""
        js = real_job_status
        declared = self.tmp / "declared.json"
        self.ledger.summarize = lambda: js.summarize(_local=rows, _node=node, _fetch=fetch,
                                                     _declared_path=declared, _paused=set(paused))

    def row(self, ok, age_h=1.0, note=""):
        import time
        return {"last_run": "2026-09-28T06:00:00", "epoch": int(time.time() - age_h * 3600),
                "ok": ok, "note": note}

    def test_failed_or_overdue_job_is_not_healthy_and_is_named(self):
        # S348: the live brief printed "healthy" (bar a Dev-Loop build) beside
        # "⚠️ ytwatch ... FAILED" and "⚠️ billsnow (CUMULUS) ... FAILED".
        for label, rows, name in (
                ("failed", {"ytwatch": self.row(False, note="HTTPError 404")}, "ytwatch"),
                ("overdue", {"daily": self.row(True, age_h=30)}, "daily")):
            with self.subTest(label):
                self.real_ledger(rows)
                body = self.body()
                self.assertIn("⚠️ Needs a look", body)
                self.assertIn(f"scheduled job(s) failed or overdue: {name} — see Scheduled jobs", body)
                self.assertIn("**Next:** Check the attention flag(s) above.", body)
        self.real_ledger({"billsnow": self.row(False)}, node="CIRRUS",
                         fetch=lambda: {"billsnow": self.row(False)})
        self.assertIn("failed or overdue: billsnow (CUMULUS) — see", self.body())

    def test_resolved_held_and_unconfirmable_jobs_stay_healthy(self):
        self.real_ledger({"ytwatch": self.row(True, note="recovered after yesterday's 404s"),
                          "daily": self.row(False)}, paused={"daily"})
        body = self.body()
        self.assertIn("✅ CIRRUS healthy", body)
        self.assertIn("⏸ daily: planned maintenance; not executed", body)
        self.assertIn("✅ ytwatch", body)
        self.assertNotIn("failed or overdue", body)
        self.real_ledger({}, node="CIRRUS", fetch=lambda: None)     # CUMULUS unreachable: neutral (S57)
        body = self.body()
        self.assertIn("(CUMULUS): unreachable — can't confirm", body)
        self.assertIn("✅ CIRRUS healthy", body)


    def test_delivery_failure_cannot_record_success(self):
        cases = [(['email: sent', 'telegram: sent'], True),
                 (['email: sent', 'telegram: sent (2 parts)'], True),
                 (['email: sent', 'telegram: failed'], False),
                 (['email: error fictional', 'telegram: sent'], False),
                 (['email: sent', 'telegram: no token/user configured — skipped'], False),
                 ([], False)]
        for results, expected in cases:
            with self.subTest(results=results):
                ledger = types.ModuleType('job_status')
                ledger.record = Mock()
                with patch.dict(sys.modules, {'job_status': ledger}), \
                     patch.object(sys, 'argv', ['morning_brief.py']), \
                     patch.object(mb, 'compose', return_value=('fictional', 'fictional')), \
                     patch.object(mb, 'send_all', return_value=results):
                    if expected:
                        mb.main()
                    else:
                        with self.assertRaises(SystemExit) as err:
                            mb.main()
                        self.assertEqual(err.exception.code, 1)
                ledger.record.assert_called_once_with('morningbrief', expected,
                    '' if expected else 'delivery_failed_or_skipped')

    def test_missing_backup_outranks_everything_but_the_digest(self):
        with patch.object(mb, "gather_timemachine", lambda: ("Time Machine: volume locked", False)):
            self.pending.unlink()
            body = self.body()
        self.assertIn("⚠️ Needs a look", body)
        self.assertIn("**Next:** Time Machine is not protecting this box", body)


if __name__ == "__main__":
    unittest.main()
