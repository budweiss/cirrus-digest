"""S809: spend_watch.py. Temp files only; nothing is sent and no live file is read (T32)."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import spend_watch as sw

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)
CFG = {"version": 1, "first_day": "2026-12-22", "measured_from": "2026-12-23", "last_day": "2027-01-05",
       "names": {"scout": "Halftime scout", "skywarden": "Skywarden"},
       "hosts": {"box": {"label": "BOX", "server_total": 5.0, "unlisted": 0.25,
                         "task_daily_usd": {"scout": 0.70, "renewal-tests": 8.0, "skywarden": 1.0}}}}


def row(cost, task="scout", ts="2026-12-23T12:00:00+00:00", provider="anthropic", session=None):
    return {"ts": ts, "task": task, "session_id": session or task, "provider": provider, "cost": cost}


class SpendWatch(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name)
        self.sent = []

    def run_check(self, rows, now=NOW, result="sent", cfg=CFG, tail="", **kw):
        (self.dir / "cfg.json").write_text(json.dumps(cfg))
        (self.dir / "ledger").write_text("".join(json.dumps(r) + "\n" for r in rows) + tail)

        def send(text):
            self.sent.append(text)
            return result
        return sw.check("box", now=now, send=send, config=self.dir / "cfg.json",
                        ledger=self.dir / "ledger", state_path=self.dir / "state.json", **kw)

    def test_below_level_is_silent(self):
        ok, note = self.run_check([row(0.69)])
        self.assertTrue(ok)
        self.assertEqual(self.sent, [])
        self.assertIn("$0.69", note)

    def test_at_level_sends_once_then_again_only_when_it_doubles(self):
        self.run_check([row(0.70)])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Halftime scout: $0.70 (level $0.70)", self.sent[0])
        self.run_check([row(0.70), row(0.69)])
        self.assertEqual(len(self.sent), 1)
        self.run_check([row(0.70), row(0.71)])
        self.assertEqual(len(self.sent), 2)

    def test_the_next_notice_waits_for_twice_the_amount_last_told(self):
        for amount, count in ((1.90 * 0.7, 1), (2.00 * 0.7, 1), (3.79 * 0.7, 1), (3.81 * 0.7, 2)):
            self.run_check([row(amount)])
            self.assertEqual(len(self.sent), count, amount)

    def test_a_refused_telegram_is_tried_again(self):
        ok, _ = self.run_check([row(1.0)], result="FAILED: URLError")
        self.assertFalse(ok)
        ok, _ = self.run_check([row(1.0)])
        self.assertTrue(ok)
        self.assertEqual(len(self.sent), 2)

    def test_local_models_do_not_count(self):
        self.run_check([row(9.0, provider="vllm"), row(9.0, provider="ollama")])
        self.assertEqual(self.sent, [])

    def test_unlisted_task_uses_the_shared_level_and_never_shows_its_tag(self):
        self.run_check([row(0.30, task="scout:private-client"), row(0.30, task="", session="secret-session"),
                        row(0.30, task="odd-tag")])
        self.assertIn("Halftime scout: $0.30 (level $0.25)", self.sent[0])
        self.assertEqual(self.sent[0].count("A job without a label: $0.30 (level $0.25)"), 2)
        for raw in ("private-client", "secret-session", "odd-tag"):
            self.assertNotIn(raw, self.sent[0])

    def test_many_notices_are_split_and_only_delivered_ones_count(self):
        rows = [row(0.30, task=f"t{i}") for i in range(45)]
        cfg = json.loads(json.dumps(CFG))
        cfg["hosts"]["box"]["server_total"] = 1000
        results = iter(["sent", "FAILED: URLError"])
        (self.dir / "cfg.json").write_text(json.dumps(cfg))
        (self.dir / "ledger").write_text("".join(json.dumps(r) + "\n" for r in rows))
        got = []

        def flaky(text):
            got.append(text)
            return next(results)
        ok, _ = sw.check("box", now=NOW, send=flaky, config=self.dir / "cfg.json",
                         ledger=self.dir / "ledger", state_path=self.dir / "state.json")
        self.assertFalse(ok)
        self.run_check(rows, cfg=cfg)
        self.assertEqual([t.count("•") for t in got[:1] + self.sent], [20, 20, 5])
        self.assertTrue(all(len(t) < 4000 for t in got + self.sent))

    def test_days_before_the_first_day_are_left_out(self):
        self.run_check([row(9.0, ts="2026-12-21T12:00:00+00:00")],
                       now=datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc))
        self.assertEqual(self.sent, [])

    def test_renewal_tests_do_not_count_against_the_job_they_test(self):
        self.run_check([row(3.0, session="renewal-20261223-0440-anthropic")])
        self.assertEqual(self.sent, [])

    def test_many_small_tasks_still_pass_the_server_level(self):
        self.run_check([row(0.20, task=f"t{i}") for i in range(26)])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("All cloud calls on this server: $5.20 (level $5.00)", self.sent[0])

    def test_zero_cost_paid_call_is_named_once(self):
        self.run_check([row(0.0)])
        self.run_check([row(0.0), row(0.0)])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("recorded at $0.00", self.sent[0])

    def test_calls_after_the_last_check_of_the_day_are_caught_the_next_day(self):
        after_midnight = datetime(2026, 12, 24, 0, 52, tzinfo=timezone.utc)
        self.run_check([row(0.9, ts="2026-12-23T23:59:00+00:00")], now=after_midnight)
        self.assertIn("Dec 23:", self.sent[0])
        self.assertNotIn("Today:", self.sent[0])

    def test_trial_ends_after_the_last_day_is_checked(self):
        late = [row(0.9, ts="2027-01-05T23:59:00+00:00"), row(9.0, ts="2027-01-06T00:10:00+00:00")]
        self.run_check(late, now=datetime(2027, 1, 6, 0, 52, tzinfo=timezone.utc))
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("$9", self.sent[0])
        ok, note = self.run_check(late, now=datetime(2027, 1, 7, 0, 52, tzinfo=timezone.utc))
        self.assertTrue(ok)
        self.assertIn("trial ended", note)
        self.assertEqual(len(self.sent), 1)

    def test_half_written_last_row_waits_but_a_broken_row_fails(self):
        ok, _ = self.run_check([row(0.1)], tail='{"ts": "2026-12-23T1')
        self.assertTrue(ok)
        with self.assertRaises(ValueError):
            self.run_check([row(0.1)], tail='{"ts": "2026-12\n')

    def test_skywarden_counts_and_its_failure_does_not_hide_the_rest(self):
        cfg = json.loads(json.dumps(CFG))
        cfg["hosts"]["box"]["skywarden_ledger"] = "/nowhere"
        ok, _ = self.run_check([], cfg=cfg, sky=lambda p, w: [("2026-12-23", "skywarden", 1.5)])
        self.assertTrue(ok)
        self.assertIn("Skywarden: $1.50", self.sent[0])

        def broken(path, wanted):
            raise RuntimeError("no")
        ok, note = self.run_check([row(0.9)], cfg=cfg, sky=broken)
        self.assertFalse(ok)
        self.assertIn("Skywarden ledger not counted", note)
        self.assertIn("Halftime scout", self.sent[1])

    def test_skywarden_box_time_becomes_a_utc_day(self):
        local = datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        text = json.dumps({"ts": local.isoformat(sep=" "), "cost_usd": 0.5, "detail": "x"})
        self.assertEqual(sw.parse_skywarden(text, lambda d: True), [("2026-12-23", "skywarden", 0.5)])

    def test_dry_run_sends_and_saves_nothing(self):
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.run_check([row(1.0)], dry=True)
        self.assertIn("Halftime scout", out.getvalue())
        self.assertEqual(self.sent, [])
        self.assertFalse((self.dir / "state.json").exists())

    def test_the_real_config_loads_and_a_zero_level_is_refused(self):
        for host in ("cirrus", "cumulus1"):
            sw.load_config(host)
        bad = json.loads(json.dumps(CFG))
        bad["hosts"]["box"]["task_daily_usd"]["scout"] = 0
        with self.assertRaises(ValueError):
            self.run_check([], cfg=bad)

    def test_telewarden_reads_the_notice_as_information_not_a_fault(self):
        import telewarden
        cfg = json.loads(sw.CONFIG.read_text())
        found = [("2026-12-23", "k", 1, f"{name}: $9.99 (level $1.00)") for name in cfg["names"].values()]
        found += [("2026-12-23", "z", 1, "Skywarden: 2 paid call(s) recorded at $0.00; the price needs checking")]
        text = sw.message("CUMULUS", found, "2026-12-23")
        self.assertEqual(telewarden.classify({"job": "spend_watch", "text": text, "source": "cumulus1", "kind": None}),
                         ("info", []))
        longest = max(cfg["names"].values(), key=len) + ": 1000 paid call(s) recorded at $0.00; the price needs checking"
        self.assertLess(len(sw.message("CUMULUS", [("2026-12-23", "k", 1, longest)] * sw.PER_MESSAGE, "")), 3500)

    def test_every_listed_task_has_a_label(self):
        cfg = json.loads(sw.CONFIG.read_text())
        for box in cfg["hosts"].values():
            for task in box["task_daily_usd"]:
                self.assertNotEqual(sw.label_for(task, cfg["names"]), "A job without a label", task)

    def test_no_model_code_imports_it(self):
        users = [p.name for p in sw.HERE.glob("*.py")
                 if p.name not in ("spend_watch.py", "test_spend_watch.py") and "import spend_watch" in p.read_text()]
        self.assertEqual(users, [])


if __name__ == "__main__":
    unittest.main()
