"""S814: a request from Buddy or a client may not sit in the build queue unseen, and a
request that only asks us to read something goes to a session. Synthetic requests and
temporary folders; no production files, models or sends."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import client_watch
import dev_agent
import dev_loop
import intake
import intake_lifecycle as life
import telewarden as tw
import telewarden_worker as worker

NOW = time.mktime(time.strptime("2026-12-23 16:00", "%Y-%m-%d %H:%M"))
GMAIL = ("---------- Forwarded message --------- From: A <a@example.test> Date: Sat Subject: How to "
         "Please add this feed and fix it, then update the dashboard")
APPLE = "Begin forwarded message: From: A Subject: Ten ideas. Build this and send it"


class ReviewOnly(unittest.TestCase):
    def test_reading_requests(self):
        for subject, body in (
                ("Fwd: An article", "review for learning project " + GMAIL),
                ("Fwd: Ten ideas", "added to our learning project and possible apply " + APPLE),
                ("Fwd: An article", GMAIL),
                ("FW: An article", "FYI ________________________________ From: A Sent: today Subject: fix it"),
                ("Please review the attached schedule", ""),
                ("Article", "Can you read this and tell me your thoughts?")):
            self.assertTrue(intake.review_only(subject, body), (subject, body[:40]))

    def test_requests_for_a_change_keep_the_old_route(self):
        for subject, body in (
                ("Fwd: broken link", "Please fix this link on the dashboard. " + GMAIL),
                ("Fwd: a blog", "add this feed to our sources " + GMAIL),
                ("faster bids", "add a per-inch column to the bid sheet"),
                ("Review the report and update the dashboard", ""),
                # A quoted reply is not a forward, and its words are ours.
                ("Re: weekly report", "Sounds right. From: CUMULUS Sent: Monday Subject: please review")):
            self.assertFalse(intake.review_only(subject, body), (subject, body[:40]))


class Queue(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.notify = self.stack.enter_context(patch.object(dev_loop, "_notify_ticket"))

    def file(self, **kw):
        kw = {"origin": "user-intake", **kw}
        return dev_loop.ticket_create("buddy", ["snow"], "Fwd: An article", "review this",
                                      project_dir=self.root, **kw)

    def test_a_session_reason_moves_a_minor_request_to_a_session_and_offers_it_first(self):
        t = self.file(session_reason="only asks us to read or review something")
        self.assertEqual(t["status"], "session")
        self.assertIn("read or review", t["tier_reason"])
        self.assertEqual(self.notify.call_args.kwargs, {"offer": True})
        self.notify.reset_mock()
        self.assertEqual(self.file()["status"], "queued")
        self.notify.assert_not_called()

    def test_a_session_reason_never_releases_a_refused_request(self):
        t = dev_loop.ticket_create("buddy", [], "delete all old bids", project_dir=self.root,
                                   session_reason="only asks us to read or review something")
        self.assertEqual(t["status"], "refused")

    def test_client_mail_is_still_never_promoted_to_a_build(self):
        self.file()
        self.file(session_reason="read")
        with patch.object(dev_agent, "_read_tickets_cumulus", return_value=[]), \
                patch.object(dev_agent, "queue_append") as append:
            self.assertEqual(dev_agent.promote_tickets(self.root), 0)
        append.assert_not_called()

    def test_a_verified_reply_closes_a_build_ticket(self):
        t = self.file(meta={"message_id": "<m1@example.test>"})
        self.assertEqual(dev_loop.ticket_resolve_request(["<m1@example.test>"], "sent", self.root), [t["id"]])


class Notice(unittest.TestCase):
    def send(self, held, **kw):
        with tempfile.TemporaryDirectory() as d, \
                patch.object(dev_loop, "_hold", return_value=held), patch.object(dev_loop, "_outbox"), \
                patch("urllib.request.urlopen") as post:
            (Path(d) / "config").mkdir()
            (Path(d) / "config/credentials.json").write_text(
                json.dumps(dict(telegram_bot_token='synthetic', telegram_user_id='1')))
            dev_loop._notify_ticket("buddy", "Fwd: An article", "session", "ticket-1", d, **kw)
            return post.call_count

    def test_telewarden_first_and_sent_as_before_otherwise(self):
        self.assertEqual(self.send(True, offer=True), 0)
        self.assertEqual(self.send(False, offer=True), 1, "Telewarden down: the message still goes")
        self.assertEqual(self.send(True), 1, "a design-tier ticket is not offered")


class IntakeRun(unittest.TestCase):
    """The real route, from a mailbox row to the ticket."""

    def run_intake(self, subject, body):
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            enter = lambda *a, **k: stack.enter_context(patch.object(*a, **k))
            for name, value in (("PROJECT_DIR", root), ("FAST_POLL_STATE_PATH", root / "fast")):
                enter(intake, name, value)
            entry = {"name": "fixture", "projects": ["snow"], "limit": 10,
                     "request_kind": "build", "require_prefix": False}
            enter(intake, "load_allowlist", return_value={"fixture@example.test": entry})
            stack.enter_context(patch("runtime_config.load_sources", return_value={}))
            enter(intake, "find_account", return_value={"credential_key": "password"})
            enter(intake, "load_json", return_value=dict(password='synthetic'))
            enter(intake, "load_state", return_value={})
            for name in ("save_state", "_record_status", "append_backlog", "telegram", "log"):
                enter(intake, name, return_value=0)
            told = enter(intake, "_notify", return_value=0)
            enter(intake, "is_confirmation", return_value=[])
            enter(intake.dev_loop, "_notify_ticket")
            enter(life, "coordinate", return_value=True)
            auto = enter(intake.task_solver, "try_auto_apply_source", return_value=None)
            row = (1, "fixture@example.test", subject, body, "<fixture>")
            enter(intake, "scan_inbox", side_effect=[([row], [])])
            enter(intake, "under_limit", return_value=True)
            enter(intake, "send_ack", return_value=True)
            enter(subprocess, "Popen")
            self.assertEqual(intake.run(), 0)
            return dev_loop.ticket_load(root), auto, str(told.call_args_list)

    def test_a_forwarded_article_goes_to_a_session_and_adds_no_source(self):
        tickets, auto, told = self.run_intake("Fwd: How I add a feed", "review for learning project " + GMAIL)
        self.assertEqual([(t["status"], t["origin"], t["meta"]) for t in tickets],
                         [("session", "user-intake", {"message_id": "<fixture>"})])
        auto.assert_not_called()
        self.assertIn("READ/REVIEW", told)

    def test_a_minor_change_is_still_queued(self):
        tickets, auto, _ = self.run_intake("faster bids", "add a per-inch column to the bid sheet")
        self.assertEqual([t["status"] for t in tickets], ["queued"])
        auto.assert_called_once()


class Report(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "ticket-queue.jsonl"

    def write(self, *rows):
        self.path.write_text("".join(json.dumps({
            "id": i, "origin": origin, "status": status, "requester": who, "title": "PRIVATE TITLE",
            "created": (datetime.now() - timedelta(hours=h)).strftime(client_watch.TS_FMT),
            "meta": meta}) + "\n" for i, origin, status, who, h, meta in rows))

    def test_day_old_requests_of_every_kind_and_nothing_else(self):
        self.write(("t-buddy", "user-intake", "queued", "buddy", 25, None),
                   ("t-client", "client-deliverable", "session", "bill", 30, None),
                   ("t-new-kind", "some-later-path", "queued", "justin", 30, None),
                   ("t-young", "user-intake", "queued", "buddy", 23, None),
                   ("t-done", "user-intake", "resolved", "buddy", 90, None),
                   ("t-repair", "skywarden-repair", "queued", "skywarden", 90, None))
        rows = client_watch.open_ticket_report(path=self.path, requests_db=self.root / "none")
        self.assertEqual([r["id"] for r in rows], ["t-buddy", "t-client", "t-new-kind"])
        self.assertNotIn("PRIVATE", json.dumps(rows))

    def test_each_ticket_names_its_intake_request(self):
        mail = (1, "a@example.test", "s", "b", "<m1>")
        life.capture(self.root, mail)
        other = (2, "a@example.test", "s", "b", "<m2>")
        life.capture(self.root, other)
        life.update(self.root, other, "blocked_no_worker", "cowork", "x", {"ticket_id": "t-2"})
        self.write(("t-1", "user-intake-answer-fallback", "queued", "bill", 30, {"request_origin": "<m1>"}),
                   ("t-2", "user-intake", "queued", "bill", 30, None),
                   ("t-3", "user-intake", "queued", "bill", 30, None))
        rows = client_watch.open_ticket_report(
            path=self.path, requests_db=self.root / "data/intake-lifecycle/requests.sqlite3")
        self.assertEqual([r["request"] for r in rows],
                         [life.identity(*mail[1::3])[:16], life.identity(*other[1::3])[:16], None])

    def test_the_command_fails_when_the_queue_cannot_be_read(self):
        copy = self.root / "client_watch.py"
        copy.write_text(Path(client_watch.__file__).read_text())
        run = lambda: subprocess.run([sys.executable, str(copy), "--open-tickets"], capture_output=True, text=True)
        out = run()
        self.assertEqual((out.returncode, json.loads(out.stdout)), (0, []))
        (self.root / "logs/dev-loop/ticket-queue.jsonl").mkdir(parents=True)
        self.assertNotEqual(run().returncode, 0)


class TicketCases(unittest.TestCase):
    def setUp(self):
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"TELEWARDEN_DIR": self.dir}))
        self.sent = []

    def ticket(self, tid="ticket-20261219-1", who="buddy", age=1, **kw):
        return {"id": tid, "requester": who, "age_days": age, "status": "queued", "request": None, **kw}

    def run_pass(self, cirrus=(), cumulus1=(), now=NOW, clients=()):
        as_rows = lambda r: None if r is None else list(r)
        tw.run_pass(readers={"nimbus": lambda c: []}, now=now, clients=lambda: list(clients),
                    send=lambda text: self.sent.append(text) or True,
                    tickets=lambda: {"cirrus": as_rows(cirrus), "cumulus1": as_rows(cumulus1)})
        return [c for c in tw._load("cases.json", {}).values() if c["job"] == "request_ticket"]

    def test_both_boxes_wait_for_a_session_with_no_message_then_close(self):
        cases = self.run_pass([self.ticket()], [self.ticket(who="bill")])
        self.assertEqual(sorted(c["source"] for c in cases), ["cirrus", "cumulus1"])
        self.assertTrue(all(tw.waiting_for_session(c) for c in cases))
        self.assertEqual(len(self.run_pass([self.ticket()], [self.ticket(who="bill")], now=NOW + 300)), 2)
        line = next(l for l in tw.brief_lines(NOW + 300)[0] if "Waiting for a session (2)" in l)
        self.assertIn("ticket-20261219-1 (buddy, cirrus) open 1 day", line)
        cases = self.run_pass([], [self.ticket(who="bill")], now=NOW + 600)
        self.assertEqual({c["source"]: c["status"] for c in cases}, {"cirrus": "verified", "cumulus1": "explained"})
        self.assertEqual(self.sent, [])

    def test_still_open_after_the_wait_goes_to_buddy_once(self):
        self.run_pass([self.ticket()])
        later = NOW + tw.WAIT_H * 3600 + 60
        [case] = self.run_pass([self.ticket(age=4)], now=later)
        self.assertIsNone(worker.scope_outcome(case, NOW + 3600))
        self.assertEqual(worker.scope_outcome(case, later)[0], "needs-buddy")
        self.assertFalse(worker.in_scope(case))
        tw.set_status(case["id"], *worker.scope_outcome(case, later), now=later, send=lambda t: self.sent.append(t) or True)
        [case] = self.run_pass([self.ticket(age=9)], now=later + 5 * 86400)
        self.assertEqual(case["status"], "needs-buddy", "it may not go quiet while the ticket is open")
        needs = [t for t in self.sent if "Needs you, could not" in t]     # the weekly recap is the other one
        self.assertEqual(len(needs), 1)
        self.assertIn("open 4 days, status queued", needs[0])

    def test_an_unread_box_closes_nothing_and_is_reported(self):
        self.run_pass([self.ticket()])
        [case] = self.run_pass(None, now=NOW + 300)
        self.assertEqual(case["status"], "explained")
        self.run_pass(None, now=NOW + 300 + 2 * 3600)
        self.assertIn("Telewarden cannot read cirrus tickets", tw.brief_lines(NOW + 300 + 2 * 3600)[1])
        self.run_pass([self.ticket()], now=NOW + 3 * 3600)
        self.assertNotIn("Telewarden cannot read cirrus tickets", tw.brief_lines(NOW + 3 * 3600)[1])

    def test_a_case_marked_fixed_reopens_while_its_ticket_is_open(self):
        [case] = self.run_pass([self.ticket()])
        tw.set_status(case["id"], "fixed", "done", commit="none", undo="none", now=NOW + 60)
        [case] = self.run_pass([self.ticket()], now=NOW + 300)
        self.assertTrue(tw.waiting_for_session(case))
        self.assertIn("still open", case["history"][-1]["note"])

    def test_a_case_a_session_set_aside_stays_aside(self):
        [case] = self.run_pass([self.ticket()])
        tw.set_status(case["id"], "explained", "waits for the January data", now=NOW + 60)
        [case] = self.run_pass([self.ticket()], now=NOW + 300)
        self.assertTrue(tw.session_held(case))

    def test_one_case_per_client_request(self):
        rid = "8e787a3be282c722"
        trace = {"id": rid, "host": "CUMULUS1", "client": "bill", "subject": "s", "state": "blocked_no_worker",
                 "arrived": time.strftime("%a %Y-%m-%d %H:%M", time.localtime(NOW - 86400)), "alerted": True}
        ticket = [self.ticket(who="bill", request=rid)]
        self.assertEqual(self.run_pass(cumulus1=ticket, clients=[trace]), [])
        answered = dict(trace, state="sent_verified", answered_by="research agent")
        self.assertEqual(len(self.run_pass(cumulus1=ticket, clients=[answered], now=NOW + 300)), 1,
                         "answered but never closed: the ticket is still work")


if __name__ == "__main__":
    unittest.main()
