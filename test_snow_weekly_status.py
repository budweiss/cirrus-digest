"""S809: Bill's Monday status. Synthetic feeds, scratch state, simulated sender, no network."""
import json
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

import send_guard
from snowbrief import bill_snow_weekly as snow
from snowbrief import weekly_status as w
from test_snow_controlled_run import ControlledSnow as _Controlled

MONDAY = date(2026, 12, 28)
BASE = ("- **Central estimate:** below-to-near-normal, **~12-22\u2033**, across **~3-5 snow events + "
        "~2-4 ice/mix events**.\n")


def index(value, when=MONDAY - timedelta(days=2)):
    return f"year,month,day,x\n1950,1,1,\n{when.year},{when.month},{when.day},{value}\n"


def runs(values, start=MONDAY, members=31, key="nao"):
    old = f"0,0,{start - timedelta(days=7)},-9.0,{start}\n"      # an older run must never be mixed in
    return f"lead,member,time,{key}_index,valid_time\n" + old + "".join(
        f"{i},{m},{start},{v},{start + timedelta(days=i)}\n" for i, v in enumerate(values) for m in range(members))


def climate(fallen="T", normal="2.9", when="DECEMBER 27 2026"):
    return (f"<pre>...THE PHILADELPHIA PA CLIMATE SUMMARY FOR {when}...\nPRECIPITATION (IN)\n  SINCE JUL 1  20.1  21.0  -0.9  18.0\n"
            f"SNOWFALL (IN)\n  YESTERDAY  0.0  4.0 1990  0.1 -0.1  0.0\n  SINCE JUL 1  {fallen}  {normal}  -2.9  4.2\n  SNOW DEPTH 0\n</pre>")


def feeds(nao=0.7, nao_ens=(0.5,) * 16, ao_ens=(0.4,) * 16, **over):
    d = {w.FEEDS["nao"]: index(nao), w.FEEDS["nao_ens"]: runs(nao_ens), w.FEEDS["ao_ens"]: runs(ao_ens), w.FEEDS["climate"]: climate()}
    d.update({w.FEEDS[k]: v for k, v in over.items()})
    def get(url):
        if d[url] is None:
            raise OSError("down")
        return d[url]
    return get


class Status(unittest.TestCase):
    def level(self, **kw):
        get = feeds(**kw)
        return w.blocking({k: get(u) for k, u in w.FEEDS.items()}, MONDAY)[0]

    def test_window_is_every_monday_through_march(self):
        self.assertFalse(w.due(date(2026, 12, 21)))
        mondays = [MONDAY + timedelta(weeks=i) for i in range(14)]
        self.assertTrue(all(w.due(d) for d in mondays))
        self.assertEqual(mondays[-1], date(2027, 3, 29))
        self.assertFalse(w.due(date(2027, 4, 5)))
        for later in range(7):                               # sent Monday: silent through Sunday
            self.assertFalse(w.due(MONDAY + timedelta(days=later), later))
        self.assertTrue(w.due(MONDAY, None)); self.assertTrue(w.due(MONDAY + timedelta(days=7), 7))
        self.assertTrue(w.due(MONDAY + timedelta(days=1), 8))     # box off on Monday: Tuesday sends
        self.assertTrue(w.due(MONDAY + timedelta(days=7), 6))     # and the next Monday still sends

    def test_three_days_means_three_in_a_row(self):
        d = [MONDAY + timedelta(days=i) for i in range(9)]
        self.assertIsNone(w.negative_from([(x, -0.9) for x in d[::2]]))
        self.assertEqual(w.negative_from([(x, -0.9) for x in d[3:6]]), d[3])

    def test_a_damaged_forecast_file_is_refused(self):
        good = runs((0.5,) * 16)
        self.assertEqual(len(w.ensemble(good, MONDAY)), 16)
        for bad in (runs((0.5,) * 9), runs((0.5,) * 16, members=1) * 1 + "".join(runs((0.5,) * 16, members=1).split("\n", 2)[2] for _ in range(30)),
                    good.replace("\n4,3,", "\n4,3,", 1).replace(f"4,3,{MONDAY},0.5", f"4,3,{MONDAY},99.0"),
                    "\n".join(x for x in good.split("\n") if not x.startswith("6,"))):
            with self.assertRaises(ValueError):
                w.ensemble(bad, MONDAY)

    def test_levels(self):
        self.assertEqual(self.level(), "none")
        self.assertEqual(self.level(ao_ens=(0.4,) * 5 + (-0.9,) * 11), "early")
        self.assertEqual(self.level(nao_ens=(0.4,) * 5 + (-0.6,) * 3 + (0.1,) * 8), "forecast")
        self.assertEqual(self.level(nao_ens=(0.4,) * 5 + (-0.9,) * 2 + (0.1,) * 9), "none")   # two days is not enough
        self.assertEqual(self.level(nao=-0.5), "now")

    def test_quiet_email_is_plain_and_complete(self):
        s = w.build(BASE, _Missing(), MONDAY, "CUMULUS", get=feeds())
        for text in ("No change to the season forecast this week.", "There is no blocking now, and none shows in NOAA's forecast through January 12",
                     "+0.7 on December 26", "+0.5 to +0.5 through January 12", "a trace through December 27",
                     "Normal by then is 2.9 inches", "still 12 to 22 inches, from 3 to 5 snow events plus 2 to 4 ice", "Sources: NOAA"):
            self.assertIn(text, s["body"])
        self.assertTrue(s["body"].endswith("Thanks,\nCUMULUS\n"))
        self.assertNotIn("*", s["body"]); self.assertIsNone(snow.PROMISE.search(s["body"]))
        self.assertEqual(s["state"], {"date": "2026-12-28", "level": "none"})

    def test_a_change_is_said_first_and_in_the_subject(self):
        for old, new, word in (("none", (-0.9,) * 16, "stronger"), ("now", (0.4,) * 16, "weaker")):
            s = w.build(BASE, _State(old), MONDAY, "CUMULUS", get=feeds(nao_ens=new))
            self.assertIn("blocking outlook changed", s["subject"])
            self.assertIn("the blocking outlook changed.", s["body"].split("\n")[2])
            self.assertIn(f"change since December 21: the signal for blocking is {word}", s["body"])
        same = w.build(BASE, _State("none"), MONDAY, "CUMULUS", get=feeds())
        self.assertIn("the same as our December 21 update", same["body"]); self.assertIn("no change", same["subject"])

    def test_missing_or_old_feeds_are_named_never_filled_in(self):
        for bad in (None, index(0.7, MONDAY - timedelta(days=5)), "<html>error</html>"):
            real = feeds()
            s = w.build(BASE, _State("early"), MONDAY, "CUMULUS", get=lambda u: _or_raise(bad) if u == w.FEEDS["nao"] else real(u))
            self.assertIn("could not be read this morning, so there is no blocking update", s["body"])
            self.assertEqual(s["state"]["level"], "early")        # last known level is kept for next week
        for bad in (None, climate(when="DECEMBER 20 2026"), climate(fallen="MM"), "maintenance"):
            s = w.build(BASE, _State("none"), MONDAY, "CUMULUS", get=feeds(climate=bad))
            self.assertIn("climate report could not be read this morning", s["body"])
        self.assertIsNone(w.build(BASE, _State("none"), MONDAY, "CUMULUS", get=feeds(nao_ens=(0.1,) * 3, climate=None)))
        old_run = runs((0.5,) * 16, start=MONDAY - timedelta(days=6))
        stale = w.build(BASE, _State("none"), MONDAY, "CUMULUS", get=lambda u: old_run if u == w.FEEDS["nao_ens"] else feeds()(u))
        self.assertIn("could not be read this morning", stale["body"])

    def test_a_damaged_status_file_is_ignored(self):
        for bad in ({"date": "x", "level": "none"}, {"level": "none"}, [], {"date": None},
                    {"date": "2026-12-21", "level": []}, {"date": "2026-12-21"}):
            class Bad:
                def read_text(self):
                    return json.dumps(bad)
            self.assertNotIn("the same as our", w.build(BASE, Bad(), MONDAY, "CUMULUS", get=feeds())["body"])

    def test_unreadable_baseline_claims_no_number(self):
        self.assertEqual(w.season("nothing here"), "Our season estimate has not changed since the last update.")

    def test_status_goes_above_the_sign_off(self):
        s = w.build(BASE, _Missing(), MONDAY, "CUMULUS", get=feeds())
        out = w.add_block("Bill,\n\nFull update.\n\nThanks,\nCUMULUS\n", s, "CUMULUS")
        self.assertLess(out.index("Cold weather blocking"), out.index("Thanks,"))
        self.assertTrue(out.endswith("Thanks,\nCUMULUS\n"))
        self.assertIn("Cold weather blocking", w.add_block("No sign-off here", s, "CUMULUS"))


def _or_raise(value):
    if value is None:
        raise OSError("down")
    return value


class _Missing:
    def read_text(self):
        raise FileNotFoundError


class _State:
    def __init__(self, level):
        self.level = level

    def read_text(self):
        return json.dumps({"date": "2026-12-21", "level": self.level})


class MondayRun(_Controlled):
    """The real main() inside the window. Inherited cases re-run there too, except the silent-week one."""
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(snow, "TODAY", "2026-12-28"))
        self.stack.enter_context(patch.object(snow, "NODE", "CUMULUS"))
        self.quiet = (dict(material_change=False, reason="unchanged evidence", refresh_md="", email_subject="", email_body=""), [])
        self.use(feeds())
        original = w.build
        self.stack.enter_context(patch.object(w, "build", lambda *a: original(*a, get=self.get)))

    def use(self, get):
        self.get = get

    def sent_body(self):
        from pathlib import Path
        return Path(self.sender.call_args.args[0][4]).read_text()

    def test_healthy_quiet_does_not_create_delivery_receipt(self):
        self.decide.return_value = self.quiet
        self.baseline.write_text(BASE)
        self.run_job()
        self.assertEqual(self.sender.call_count, 1)
        self.assertEqual(self.sender.call_args.kwargs["env"]["CC_EMAIL"], "copy@example.invalid")
        self.assertIn("No change to the season forecast this week.", self.sent_body())
        self.assertTrue(self.record.call_args.args[2].startswith("sent weekly status"))
        self.assertIsNotNone(send_guard.already_sent_today("billsnow"))
        self.assertEqual(self.baseline.read_text(), BASE)                       # a quiet week never moves the baseline
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["weekly-status.json"])
        self.run_job()
        self.assertEqual(self.sender.call_count, 1)                             # a restart cannot send twice

    def test_quiet_dry_run_shows_the_email_and_changes_nothing(self):
        self.decide.return_value = self.quiet
        text = self.run_job(dry=True)
        self.assertIn("would send the WEEKLY STATUS", text); self.assertIn("a trace through December 27", text)
        self.sender.assert_not_called(); self.assertEqual(list((self.root / "out").iterdir()), [])

    def test_no_feeds_on_a_quiet_week_fails_so_the_catch_up_retries(self):
        self.use(feeds(nao_ens=(0.1,) * 3, climate=None)); self.decide.return_value = self.quiet
        self.run_job()
        self.sender.assert_not_called(); self.assertEqual(self.exit_code, 1)
        self.assertEqual(self.record.call_args.args[1:], (False, "send failed"))

    def test_failed_send_leaves_last_weeks_status(self):
        self.decide.return_value = self.quiet; self.sender.return_value.returncode = 1
        self.run_job()
        self.assertEqual(self.exit_code, 1); self.assertEqual(list((self.root / "out").iterdir()), [])

    def test_full_update_carries_the_status_too(self):
        self.run_job()
        self.assertIn("synthetic body", self.sent_body()); self.assertIn("Cold weather blocking", self.sent_body())
        self.assertIn("sent material update", self.record.call_args.args[2])

    def test_full_update_without_feeds_says_so(self):
        self.use(feeds(nao_ens=(0.1,) * 3, climate=None)); self.run_job()
        self.assertIn("synthetic body", self.sent_body()); self.assertIn("could not be read this morning", self.sent_body())
        self.assertFalse((self.root / "out" / "weekly-status.json").exists())

    def test_a_restart_later_in_the_week_stays_silent(self):
        self.decide.return_value = self.quiet
        send_guard.mark_sent("billsnow", "monday", now=datetime(2026, 12, 28))
        with patch.object(snow, "TODAY", "2026-12-30"):
            self.run_job()
        self.sender.assert_not_called(); self.assertEqual(self.exit_code, 0)
        self.assertIn("no material change", self.record.call_args.args[2])

    # Asserts the exact pre-window body; the full-update case above covers the window.
    test_successful_simulated_delivery_suppresses_replay_before_decision = None


del _Controlled
if __name__ == "__main__":
    unittest.main()
