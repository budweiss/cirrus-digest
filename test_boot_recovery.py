"""S694 boot_recovery: schedule maths, Telewarden's view of the summary, once per boot."""
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import boot_recovery as B
import telegram_outbox as O
import telewarden as T


def ts(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M").timestamp()


OUTAGE = (ts("2026-11-26 18:27"), ts("2026-11-27 19:05"))     # CIRRUS, 11-27


class Schedule(unittest.TestCase):
    def test_daily_job_inside_the_outage_is_due_once(self):
        self.assertEqual(B.cal_hits({"Hour": 4, "Minute": 50}, *OUTAGE), [ts("2026-11-27 04:50")])

    def test_two_times_a_day_and_a_list(self):
        hits = B.cal_hits([{"Hour": 13, "Minute": 15}, {"Hour": 17, "Minute": 0}], *OUTAGE)
        self.assertEqual(hits, [ts("2026-11-27 13:15"), ts("2026-11-27 17:00")])

    def test_monday_job_not_due_thursday_to_friday(self):
        self.assertEqual(B.cal_hits({"Weekday": 1, "Hour": 8, "Minute": 30}, *OUTAGE), [])

    def test_sunday_is_0_or_7(self):
        sun = (ts("2026-11-29 00:00"), ts("2026-11-29 23:00"))
        self.assertEqual(B.cal_hits({"Weekday": 7, "Hour": 9, "Minute": 0}, *sun),
                         B.cal_hits({"Weekday": 0, "Hour": 9, "Minute": 0}, *sun))
        self.assertEqual(len(B.cal_hits({"Weekday": 0, "Hour": 9, "Minute": 0}, *sun)), 1)

    def test_missing_minute_is_a_wildcard_like_launchd(self):
        hits = B.cal_hits({"Hour": 4}, ts("2026-11-27 03:00"), ts("2026-11-27 06:00"))
        self.assertEqual(len(hits), 60)
        self.assertEqual(B.cal_hits({"Hour": 4}, ts("2026-11-27 03:00"), ts("2026-11-27 06:00"),
                                    first_only=True), [ts("2026-11-27 04:00")])

    def test_systemctl_show_time(self):
        self.assertEqual(B.epoch("Fri 2026-11-27 19:07:24 EST"), ts("2026-11-27 19:07") + 24)
        self.assertEqual(B.epoch("n/a"), 0)
        self.assertEqual(B.epoch(""), 0)


OK = """Boot recovery CUMULUS1: booted 11-27 19:07, last alive 11-26 18:29 (journal), off for 24.6 h.
Ready after boot: DNS 0 s, CIRRUS 3 s, CUMULUS2 40 s, keys file 0 s, user manager 0 s.
Ran since boot (12): alopecia-collect, cirrus-hoaleads, halftime-routing, foundation-renewal.
Re-run after the outage (3): cirrus-autoupdate, cirrus-billwatch-approvals, cirrus-cloudflaredupdate.
Skipped by the outage, left to their next run (1): shoredigest (next 12-01 08:30).
2 private job(s) skipped, not re-run.
CUMULUS2 model server answering (210 s).
bill mail of 11-27 16:06 (during the downtime): request d40874bb330d sent_verified
Bot commands since boot: 0. Telegram keeps bot messages 24 h, so any sent 11-26 18:29 to 11-26 19:07 are gone; check with Buddy.
Everything checked is up."""

BAD = OK.replace("Everything checked is up.",
                 "⚠ alopecia-brief: catch-up run at boot ended exit-code (exit 1)\n"
                 "⚠ bill mail of 11-28 10:05: request 8e787a3be282 is blocked_no_worker, not answered yet")


class TelewardenView(unittest.TestCase):
    def row(self, text):
        return {"job": "boot_recovery", "text": text, "source": "cumulus1", "kind": None}

    def test_clean_summary_is_info_not_a_case(self):
        self.assertEqual(T.classify(self.row(OK)), ("info", []))

    def test_each_problem_line_is_one_case(self):
        kind, cases = T.classify(self.row(BAD))
        self.assertEqual(kind, "warning")
        self.assertEqual([c[1][:2] for c in cases], ["⚠ ", "⚠ "])
        self.assertEqual(len(cases), 2)

    def test_summary_may_be_held_not_forced_out_or_private(self):
        self.assertIn("boot_recovery", O.HOLD_JOBS)
        for text in (OK, BAD):
            self.assertFalse(O.SEND_RE.search(text))
            self.assertFalse(T.is_private(self.row(text)))


class Cumulus2Summary(unittest.TestCase):
    """S696: CUMULUS1 reads CUMULUS2's summary through a forced command."""
    START, BOOT = int(ts("2026-11-26 18:30")), int(ts("2026-11-27 19:07"))   # the command prints whole seconds
    C2_OK = "Boot recovery CUMULUS2: booted 11-27 19:07, ...\nNo scheduled run fell inside the downtime.\nEverything checked is up.\n"

    def read(self, rc, out):
        return B.c2_read(rc, out, self.START)

    def test_this_boots_summary_is_read_and_clean_is_not_a_case(self):
        final, info, probs = self.read(0, f"boot {self.BOOT} written {self.BOOT + 300}\n{self.C2_OK}")
        self.assertTrue(final)
        self.assertEqual(probs, [])
        self.assertIn("everything checked is up", info[0])
        self.assertEqual(T.warning_items(OK.replace("Everything checked is up.", info[0])), [])

    def test_its_problem_lines_become_ours(self):
        out = f"boot {self.BOOT} written {self.BOOT + 300}\n" + self.C2_OK.replace(
            "Everything checked is up.", "⚠ ssh.service is failed\n⚠ CUMULUS1 unreachable after 600 s")
        final, info, probs = self.read(0, out)
        self.assertTrue(final)
        self.assertEqual(probs, ["⚠ CUMULUS2: ssh.service is failed", "⚠ CUMULUS2: CUMULUS1 unreachable after 600 s"])
        self.assertIn("2 line(s)", info[0])

    def test_not_written_yet_or_unreadable_keeps_trying_then_warns(self):
        self.assertEqual(self.read(0, f"boot {self.BOOT} written {self.START}\nold text\n")[:2], (False, []))
        self.assertEqual(self.read(255, "")[:2], (False, []))
        self.assertIn("unreadable", self.read(255, "")[2][0])
        self.assertIn("unreadable", self.read(0, "Permission denied\n")[2][0])

    def test_box_that_stayed_up_has_no_new_summary_and_no_case(self):
        old = self.START - 86400
        final, info, probs = self.read(0, f"boot {old} written {old + 300}\n⚠ an old problem\n")
        self.assertTrue(final)
        self.assertEqual(probs, [])
        self.assertEqual(T.warning_items(info[0]), [])

    def test_only_the_dedicated_key_is_offered(self):
        self.assertIn("IdentitiesOnly=yes", B.C2_READ)
        self.assertIn("StrictHostKeyChecking=yes", B.C2_READ)
        self.assertTrue(B.C2_READ[B.C2_READ.index("-i") + 1].endswith("/.ssh/boot_recovery_c2"))


class OncePerBoot(unittest.TestCase):
    def test_boot_run_once_then_heartbeats(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(B, "STATE", Path(td)), patch.object(B, "boot_id", return_value="boot-a"), \
                    patch.object(B, "boot_time", return_value=1000), patch.object(B, "run", return_value=0) as run:
                B.auto()
                B.auto()
                self.assertEqual(run.call_count, 1)
                self.assertTrue((Path(td) / "heartbeat").exists())
            with patch.object(B, "STATE", Path(td)), patch.object(B, "boot_id", return_value="boot-b"), \
                    patch.object(B, "boot_time", return_value=2000), patch.object(B, "run", return_value=0) as run:
                B.auto()
                self.assertEqual(run.call_count, 1)

    def test_unit_start_runs_once_per_boot_but_dry_runs_always_look(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(B, "STATE", Path(td)), patch.object(B, "boot_id", return_value="boot-a"), \
                    patch.object(B, "boot_time", return_value=1000), patch.object(B, "run", return_value=0) as run:
                B.main([])
                B.main([])
                B.main(["--dry-run"])
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args_list[1].kwargs, {"dry": True, "since": None})

    def test_heartbeat_before_boot_is_last_alive(self):
        with tempfile.TemporaryDirectory() as td:
            hb = Path(td) / "heartbeat"
            hb.touch()
            t = time.time() - 3600
            import os
            os.utime(hb, (t, t))
            with patch.object(B, "STATE", Path(td)), patch.object(B, "DARWIN", True):
                self.assertEqual(B.last_alive(time.time())[1], "heartbeat")
                # S697: a heartbeat newer than the boot means this boot was already handled.
                # Never the guessed 24 h outage (12-01: 25 false skips and 3 needless re-runs).
                self.assertEqual(B.last_alive(t - 60), (t - 60, B.HB_AFTER_BOOT))
            with patch.object(B, "STATE", Path(td) / "none"), patch.object(B, "DARWIN", True):
                self.assertEqual(B.last_alive(t)[1], "unknown, assumed 24 h")   # first install

    def test_boot_time_moving_a_second_is_still_the_same_boot(self):
        # 12-01 08:15 on CIRRUS: clock stepped -1.014 s, then +1.003 s; kern.boottime moved
        # from ...920 to ...921 and the 08:26 tick ran the boot recovery a second time.
        with tempfile.TemporaryDirectory() as td:
            with patch.object(B, "STATE", Path(td)), patch.object(B, "boot_id", return_value="1F81-boot"), \
                    patch.object(B, "run", return_value=0) as run:
                with patch.object(B, "boot_time", return_value=1796130920):
                    B.auto()
                with patch.object(B, "boot_time", return_value=1796130921):
                    B.auto()
                self.assertEqual(run.call_count, 1)

    def test_a_pre_s697_mark_counts_as_this_boot_and_is_upgraded(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "booted").write_text("1796130921\n")
            with patch.object(B, "STATE", Path(td)), patch.object(B, "boot_id", return_value="1F81-boot"), \
                    patch.object(B, "boot_time", return_value=1796130921), \
                    patch.object(B, "run", return_value=0) as run:
                B.auto()
                self.assertEqual(run.call_count, 0)
                self.assertEqual((Path(td) / "booted").read_text().strip(), "1F81-boot")
            with patch.object(B, "STATE", Path(td)), patch.object(B, "boot_id", return_value="next-boot"), \
                    patch.object(B, "boot_time", return_value=1798809321), \
                    patch.object(B, "run", return_value=0) as run:
                B.auto()
                self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
