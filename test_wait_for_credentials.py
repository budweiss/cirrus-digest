"""S697 wait_for_credentials.sh: CIRRUS jobs wait at boot for the keys file.

Every test uses a temp directory and an injected CIRRUS_CREDS_PATH; none reads
or touches the live config/credentials.json.
"""
import os
import plistlib
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
WRAPPER = HERE / "wait_for_credentials.sh"
LIVE_WRAPPER = "/Users/buddy/projects/cirrus-digest/wait_for_credentials.sh"


class Wait(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.target = self.tmp / "ram" / "credentials.json"   # the RAM-disk file
        self.link = self.tmp / "credentials.json"             # config/credentials.json
        self.link.symlink_to(self.target)                     # dangling, as at boot
        self.marker = self.tmp / "ran"

    def start(self, limit="30", cmd=None):
        env = dict(os.environ, CIRRUS_CREDS_PATH=str(self.link), CIRRUS_CREDS_WAIT_S=limit)
        cmd = cmd or ["/bin/sh", "-c", 'date +%s > "$0"; echo job-ran', str(self.marker)]
        return subprocess.Popen([str(WRAPPER), *cmd], env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_waits_for_a_missing_target_then_runs(self):
        p = self.start()
        time.sleep(3)
        self.assertIsNone(p.poll(), "job started before the keys file existed")
        self.assertFalse(self.marker.exists())
        self.target.parent.mkdir()
        made = time.time()
        self.target.write_text('{"k": "test-only"}')
        out, err = p.communicate(timeout=15)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(out.strip(), "job-ran")
        self.assertGreaterEqual(int(self.marker.read_text()), int(made))
        self.assertIn("keys file ready after", err)
        self.assertNotIn("test-only", out + err)

    def test_a_half_written_file_is_not_ready(self):
        self.target.parent.mkdir()
        self.target.write_text('{"k": "te')                   # age -d still writing
        p = self.start()
        time.sleep(3)
        self.assertIsNone(p.poll())
        self.target.write_text('{"k": "test-only"}')
        out, _ = p.communicate(timeout=15)
        self.assertEqual(out.strip(), "job-ran")

    def test_ready_file_starts_at_once_and_quietly(self):
        self.target.parent.mkdir()
        self.target.write_text("{}")
        t0 = time.time()
        p = self.start()
        out, err = p.communicate(timeout=15)
        self.assertLess(time.time() - t0, 2)
        self.assertEqual((out.strip(), err), ("job-ran", ""))

    def test_gives_up_and_runs_the_job_so_it_reports_its_own_failure(self):
        p = self.start(limit="2", cmd=["/bin/sh", "-c", "exit 7"])
        _, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 7)                     # exec: the job's exit code
        self.assertIn("not readable after 2s; starting sh -c exit 7 anyway", err)


class Plists(unittest.TestCase):
    """The three boot-racing daemons go through the wrapper, schedules unchanged."""
    EXPECT = {
        "com.cirrus.bot": (None, ["/usr/bin/python3", "/Users/buddy/projects/cirrus-digest/cirrus_bot.py"]),
        "com.cirrus.foundationrenewal": ({"Hour": 4, "Minute": 50}, None),
        "com.cirrus.foundationrenewalauto": ({"Hour": 10, "Minute": 0}, None),
    }

    def test_wrapper_first_and_schedule_kept(self):
        for label, (cal, args) in self.EXPECT.items():
            pl = plistlib.loads((HERE / (label + ".plist")).read_bytes())
            self.assertEqual(pl["ProgramArguments"][0], LIVE_WRAPPER, label)
            self.assertEqual(pl.get("StartCalendarInterval"), cal, label)
            self.assertNotIn("StartInterval", pl, label)
            self.assertNotIn("Disabled", pl, label)
            if args:
                self.assertEqual(pl["ProgramArguments"][1:], args, label)
            else:
                self.assertEqual(pl["ProgramArguments"][2:4], [
                    "/Users/buddy/projects/cirrus-digest/renewal_recovery.py", "--job"], label)

    def test_wrapper_is_executable(self):
        self.assertTrue(os.access(WRAPPER, os.X_OK))


if __name__ == "__main__":
    unittest.main()
