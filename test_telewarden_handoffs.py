"""S722: the weekly recap counts why client requests went to a person.
Synthetic traces and a temporary Telewarden folder; no production files, network or sends."""
import os
import tempfile
import time
import unittest

import telewarden as tw

NOW = time.mktime(time.strptime("2026-12-13 19:00", "%Y-%m-%d %H:%M"))   # a Sunday after 18:00
SINCE = NOW - 7 * 86400


def trace(hours_ago, handoff=None, shadow=None, subject="PRIVATE subject", client="bill"):
    t = {"id": "%016x" % int(hours_ago * 1000), "host": "CUMULUS1", "client": client, "subject": subject,
         "arrived": time.strftime("%a %Y-%m-%d %H:%M", time.localtime(NOW - hours_ago * 3600)),
         "state": "blocked_no_worker", "owner": "cowork", "next_action": "PRIVATE action text",
         "handoff": handoff}
    if shadow:
        t["attachment_shadow"] = shadow
    return t


class Handoffs(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.old = os.environ.get("TELEWARDEN_DIR")
        os.environ["TELEWARDEN_DIR"] = self.dir.name

    def tearDown(self):
        if self.old is None:
            os.environ.pop("TELEWARDEN_DIR", None)
        else:
            os.environ["TELEWARDEN_DIR"] = self.old
        self.dir.cleanup()

    def test_counts_this_weeks_reasons_in_plain_words_and_nothing_private(self):
        traces = [trace(5, "attachment_requires_file_worker", "drafted"),
                  trace(30, "attachment_requires_file_worker", "not_readable"),
                  trace(50, "attachment_requires_file_worker", "drafted"),
                  trace(70, "media_requires_video_or_audio_worker"),
                  trace(90, "some_new_code"),
                  trace(10),                                       # answered normally: not counted
                  trace(8 * 24, "research_stuck")]                 # last week: not counted
        text = "\n".join(tw.handoff_lines(traces, SINCE, NOW))
        self.assertIn("Handed to a person (5):", text)
        self.assertIn("- File attached: 3 (keeps coming back: worth building for)", text)
        self.assertIn("- Asked for video or audio: 1", text)
        self.assertIn("- some new code: 1", text)
        self.assertIn("- Local file drafts, shadow mode: 2 written, 1 not written", text)
        self.assertNotIn("Research agent", text)
        for private in ("PRIVATE", "bill"):
            self.assertNotIn(private, text)
        # Most frequent first.
        self.assertLess(text.index("File attached"), text.index("Asked for video"))

    def test_a_box_that_could_not_be_read_is_named_not_hidden(self):
        self.assertEqual(tw.handoff_lines([], SINCE, NOW, ["CUMULUS1"]),
                         ["\nHand-off count incomplete: could not read CUMULUS1."])
        self.assertEqual(tw.handoff_lines([], SINCE, NOW), [])

    def test_weekly_recap_reads_traces_only_when_it_is_due(self):
        calls, sent = [], []
        send = lambda text: sent.append(text) or True

        def traces(failed):
            calls.append(1)
            failed.append("CUMULUS1")
            return [trace(5, "attachment_requires_file_worker", "drafted")]
        tw.maybe_weekly(SINCE, send=send, traces=traces)           # first pass only sets the start
        tw.maybe_weekly(SINCE + 3600, send=send, traces=traces)     # not due yet
        self.assertEqual((calls, sent), ([], []))
        self.assertTrue(tw.maybe_weekly(NOW, send=send, traces=traces))
        self.assertEqual(len(calls), 1)
        self.assertIn("- File attached: 1", sent[-1])
        self.assertIn("could not read CUMULUS1", sent[-1])
        self.assertFalse(tw.maybe_weekly(NOW + 300, send=send, traces=traces))
        self.assertEqual(len(calls), 1)

    def test_without_traces_the_recap_is_unchanged(self):
        self.assertNotIn("Handed to a person", tw.weekly_text(SINCE, NOW))


if __name__ == '__main__':
    unittest.main()
