"""S697 brave_plan: the status call retries an ssh failure (CUMULUS1 not reachable yet
at boot); a plan switch never repeats. Synthetic: subprocess and sleep are patched."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import brave_plan as BP


def done(rc, out=""):
    return SimpleNamespace(returncode=rc, stdout=out)


class RemoteRetry(unittest.TestCase):
    def test_status_waits_for_the_network_at_boot(self):
        replies = [done(255), done(255), done(0, '{"active": "postpaid"}\n')]
        with patch.object(BP.subprocess, "run", side_effect=replies) as run, \
                patch.object(BP.time, "sleep") as nap:
            self.assertEqual(BP._remote("status 2026-12", tries=4), {"active": "postpaid"})
        self.assertEqual((run.call_count, nap.call_count), (3, 2))

    def test_status_gives_up_after_four_tries(self):
        with patch.object(BP.subprocess, "run", return_value=done(255)) as run, \
                patch.object(BP.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, r"rc 255"):
                BP._remote("status 2026-12", tries=4)
        self.assertEqual(run.call_count, 4)

    def test_a_switch_is_tried_once(self):
        with patch.object(BP.subprocess, "run", return_value=done(255)) as run, \
                patch.object(BP.time, "sleep") as nap:
            with self.assertRaises(RuntimeError):
                BP._remote("use prepaid")
        self.assertEqual((run.call_count, nap.call_count), (1, 0))

    def test_a_remote_error_is_not_retried(self):
        with patch.object(BP.subprocess, "run", return_value=done(1)) as run, \
                patch.object(BP.time, "sleep"):
            with self.assertRaises(RuntimeError):
                BP._remote("status 2026-12", tries=4)
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
