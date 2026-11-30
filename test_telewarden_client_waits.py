"""S696: an unanswered client email becomes one needs-buddy case after CLIENT_WAIT_H.
Synthetic traces and a temporary Telewarden folder; no production files, models or sends."""
import os
import tempfile
import time
import unittest

import telewarden as tw

NOW = time.mktime(time.strptime("2026-11-25 16:00", "%Y-%m-%d %H:%M"))   # a Wednesday


def trace(hours_ago, state="blocked_no_worker", by=None, rid="8e787a3be282c722", client="bill"):
    t = time.localtime(NOW - hours_ago * 3600)
    return {"id": rid, "host": "CUMULUS1", "client": client, "subject": "Re: Research",
            "arrived": time.strftime("%a %Y-%m-%d %H:%M", t), "state": state, "owner": "cowork",
            "next_action": "request needs a research/file/tool worker; reconcile full mail and assign",
            "answered_by": by}


class ClientWaits(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.old = os.environ.get("TELEWARDEN_DIR")
        os.environ["TELEWARDEN_DIR"] = self.dir.name
        self.sent = []

    def tearDown(self):
        if self.old is None:
            os.environ.pop("TELEWARDEN_DIR", None)
        else:
            os.environ["TELEWARDEN_DIR"] = self.old
        self.dir.cleanup()

    def run_pass(self, traces, now=NOW):
        send = lambda text: self.sent.append(text) or True
        tw.run_pass(readers={"nimbus": lambda c: []}, now=now, send=send, clients=lambda: traces)
        return tw._load("cases.json", {})

    def test_unanswered_past_wait_needs_buddy_once_then_closes(self):
        cases = self.run_pass([trace(tw.CLIENT_WAIT_H + 1)])
        client = [c for c in cases.values() if c["job"] == "client_request"]
        self.assertEqual([c["status"] for c in client], ["needs-buddy"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Needs you", self.sent[0])
        self.assertIn('bill, "Re: Research"', self.sent[0])
        self.run_pass([trace(tw.CLIENT_WAIT_H + 1)], now=NOW + 300)
        self.assertEqual(len(self.sent), 1, "one message per request, not one per pass")
        cases = self.run_pass([trace(tw.CLIENT_WAIT_H + 1, "sent_verified", "Cowork session")], now=NOW + 600)
        self.assertEqual(cases[client[0]["id"]]["status"], "verified")
        self.assertEqual(len(self.sent), 1)

    def test_a_request_the_research_agent_already_alerted_gets_a_silent_case(self):
        # S701: one alert per request. The research agent's stuck notice or two-hour
        # alert already reached Buddy; the 6-hour case is listed but sends nothing.
        cases = self.run_pass([dict(trace(tw.CLIENT_WAIT_H + 1), alerted=True)])
        client = [c for c in cases.values() if c["job"] == "client_request"]
        self.assertEqual([c["status"] for c in client], ["needs-buddy"])
        self.assertIn("no second message", client[0]["history"][-1]["note"])
        self.assertEqual(self.sent, [])
        cases = self.run_pass([dict(trace(tw.CLIENT_WAIT_H + 1, "sent_verified", "Cowork session"), alerted=True)],
                              now=NOW + 600)
        self.assertEqual(cases[client[0]["id"]]["status"], "verified")

    def test_young_answered_or_worker_owned_requests_make_no_case(self):
        cases = self.run_pass([trace(tw.CLIENT_WAIT_H - 1, rid="a" * 16),
                               trace(30, "sent_verified", "research agent", rid="b" * 16),
                               trace(30, "working", "the lesson-build worker", rid="c" * 16),
                               trace(30, "noted", rid="d" * 16)])
        self.assertFalse([c for c in cases.values() if c["job"] == "client_request"])
        self.assertEqual(self.sent, [])

    def test_progress_check_only_counts_until_the_client_writes_again(self):
        q = "nobody yet: the answer workflow sent only its fixed progress-check question (no model)"
        cases = self.run_pass([trace(8, "sent_verified", q, rid="e" * 16)])
        self.assertEqual(len(self.sent), 1)
        cid = next(c["id"] for c in cases.values() if c["job"] == "client_request")
        cases = self.run_pass([trace(8, "sent_verified", q, rid="e" * 16),
                               trace(1, "sent_verified", "research agent", rid="f" * 16)], now=NOW + 300)
        self.assertEqual(cases[cid]["status"], "verified")
        self.assertEqual(cases[cid]["history"][-1]["note"], "the client wrote again")

    def test_a_client_notice_is_not_dropped_by_the_daily_cap(self):
        state = tw._load("state.json", {})
        state["notified"] = {tw._day(NOW): tw.NOTIFY_PER_DAY}
        tw._save("state.json", state)
        self.run_pass([trace(tw.CLIENT_WAIT_H + 2)])
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(tw.notify("an ordinary notice", send=lambda t: self.sent.append(t) or True, now=NOW))

    def test_the_11_28_stall_would_have_been_caught_the_same_day(self):
        # Bill's email arrived 10:10; with the 6 h wait it reaches Buddy by 16:15, not 21 h later.
        self.assertLessEqual(tw.CLIENT_WAIT_H, 8)

    def test_each_stuck_request_keeps_its_own_case(self):
        # S699: tw-87a890cd3e merged Bill's 07:23 and 10:10 requests with one subject.
        text = ('CUMULUS research agent could not answer Bill\'s "Re: Research": ' + 'no source. ' * 20 +
                'No reply was sent. [request %s]')
        first, second = tw.norm(text % "8e787a3be282"), tw.norm(text % "0c1f2d3e4a5b")
        self.assertNotEqual(first, second)
        self.assertEqual(first, tw.norm(text % "8e787a3be282"))
        self.assertEqual(tw.norm("job failed abc1234def"), tw.norm("job failed 9f8e7d6c5b"))  # other ids still fold


if __name__ == "__main__":
    unittest.main()
