#!/usr/bin/env python3
"""S750 phase 2 fixes 2 and 3 in cirrus_api.py, offline.

Fix 2: /write/file refuses Python that does not compile, swaps the new file in
with os.replace, keeps the old one as <name>.bak and logs name + byte count.
Fix 3: /admin/deploy and /admin/deploy-all take an optional sha and deploy
exactly that commit; a later commit on main is not deployed.

Runs where Flask is installed (CIRRUS's Python 3.9); skipped elsewhere.
Every path is a temporary directory: no live checkout, log or box is touched.
"""
import importlib
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
TOKEN = "test-token-not-a-secret"

try:
    import flask  # noqa: F401
    HAVE_FLASK = True
except ImportError:
    HAVE_FLASK = False


def _import_api():
    """Import cirrus_api with HOME pointing at a stand-in credentials file."""
    home = tempfile.mkdtemp(prefix="api-home-")
    cfg = Path(home) / "projects/cirrus-digest/config"
    cfg.mkdir(parents=True)
    (cfg / "credentials.json").write_text(json.dumps({"api_token": TOKEN}))
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = home
    try:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        sys.modules.pop("cirrus_api", None)
        return importlib.import_module("cirrus_api")
    finally:
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home


def _git(cwd, *args):
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "-c", "init.defaultBranch=main", *args],
                       cwd=str(cwd), capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(f"git {args} failed: {r.stdout}{r.stderr}")
    return r.stdout.strip()


@unittest.skipUnless(HAVE_FLASK, "Flask not installed here (CIRRUS has it)")
class WriteFileTests(unittest.TestCase):
    def setUp(self):
        self.api = _import_api()
        self.dir = Path(tempfile.mkdtemp(prefix="api-proj-"))
        self.api.PROJECT_DIR = self.dir
        self.client = self.api.app.test_client()
        self.target = self.dir / "cirrus_bot.py"
        self.target.write_text("x = 1\n")
        os.chmod(self.target, 0o750)

    def post(self, name, content, token=TOKEN):
        return self.client.post(f"/write/file/{name}", json={"content": content},
                                headers={"X-API-Token": token})

    def log_text(self):
        p = self.dir / "logs" / "api-error.log"
        return p.read_text() if p.exists() else ""

    def test_good_write_replaces_keeps_backup_and_logs_name_and_bytes(self):
        r = self.post("cirrus_bot.py", "x = 2  # NEWCONTENT\n")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertEqual(body["status"], "written")
        self.assertEqual(body["rollback"], "cirrus_bot.py.bak")
        self.assertEqual(self.target.read_text(), "x = 2  # NEWCONTENT\n")
        self.assertEqual((self.dir / "cirrus_bot.py.bak").read_text(), "x = 1\n")
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o750)  # mode kept
        log = self.log_text()
        self.assertIn("write-file cirrus_bot.py 20 bytes written", log)
        self.assertNotIn("NEWCONTENT", log)  # never the content
        leftovers = [p.name for p in self.dir.iterdir()
                     if p.name not in ("cirrus_bot.py", "cirrus_bot.py.bak", "logs")]
        self.assertEqual(leftovers, [])  # no temporary file left behind

    def test_syntax_error_is_refused_and_old_file_unchanged(self):
        r = self.post("cirrus_bot.py", "def broken(:\n")
        self.assertEqual(r.status_code, 400)
        self.assertIn("does not compile", r.get_json()["error"])
        self.assertEqual(self.target.read_text(), "x = 1\n")
        self.assertFalse((self.dir / "cirrus_bot.py.bak").exists())
        self.assertIn("cirrus_bot.py 13 bytes refused: does not compile", self.log_text())

    def test_name_not_on_the_list_is_refused(self):
        r = self.post("evil.py", "x = 1\n")
        self.assertEqual(r.status_code, 403)
        self.assertFalse((self.dir / "evil.py").exists())
        self.assertIn("(name not on the list) 0 bytes refused", self.log_text())

    def test_second_write_backup_holds_the_previous_version(self):
        self.assertEqual(self.post("cirrus_bot.py", "x = 2\n").status_code, 200)
        self.assertEqual(self.post("cirrus_bot.py", "x = 3\n").status_code, 200)
        self.assertEqual(self.target.read_text(), "x = 3\n")
        self.assertEqual((self.dir / "cirrus_bot.py.bak").read_text(), "x = 2\n")

    def test_missing_token_is_refused_before_anything(self):
        r = self.post("cirrus_bot.py", "x = 9\n", token="wrong")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.target.read_text(), "x = 1\n")
        self.assertEqual(self.log_text(), "")


@unittest.skipUnless(HAVE_FLASK, "Flask not installed here (CIRRUS has it)")
class PinnedDeployTests(unittest.TestCase):
    """A bare origin, a dev clone that pushes, and a box clone the API pulls."""

    def setUp(self):
        self.api = _import_api()
        root = Path(tempfile.mkdtemp(prefix="api-git-"))
        self.origin, self.dev, self.box = root / "origin.git", root / "dev", root / "box"
        _git(root, "init", "-q", "--bare", str(self.origin))
        _git(root, "clone", "-q", str(self.origin), str(self.dev))
        self.a = self.commit("a")
        _git(self.dev, "push", "-q", "origin", "HEAD:main")
        _git(root, "clone", "-q", "-b", "main", str(self.origin), str(self.box))
        self.b = self.commit("b")  # the commit the caller tested
        self.c = self.commit("c")  # pushed later by someone else
        _git(self.dev, "push", "-q", "origin", "HEAD:main")
        self.api.PROJECT_DIR = self.box
        self.client = self.api.app.test_client()
        stub = types.ModuleType("runtime_config")
        stub.check_all = lambda path: None
        patcher = mock.patch.dict(sys.modules, {"runtime_config": stub})
        patcher.start()
        self.addCleanup(patcher.stop)

    def commit(self, name):
        (self.dev / f"{name}.txt").write_text(name)
        _git(self.dev, "add", f"{name}.txt")
        _git(self.dev, "commit", "-q", "-m", name)
        return _git(self.dev, "rev-parse", "HEAD")

    def head(self):
        return _git(self.box, "rev-parse", "HEAD")

    def deploy(self, query):
        r = self.client.get(f"/admin/deploy?job=none{query}",
                            headers={"X-API-Token": TOKEN})
        return r.status_code, r.get_json()

    def test_pinned_sha_deploys_exactly_that_commit_not_the_later_one(self):
        code, body = self.deploy(f"&sha={self.b}")
        self.assertEqual(code, 200)
        self.assertTrue(body["git"]["ok"], body)
        self.assertEqual(body["git"]["head"], self.b)
        self.assertEqual(body["git"]["pinned"], self.b)
        self.assertEqual(self.head(), self.b)
        self.assertFalse((self.box / "c.txt").exists())

    def test_without_sha_behaves_as_before(self):
        code, body = self.deploy("")
        self.assertTrue(body["git"]["ok"], body)
        self.assertEqual(set(body["git"]), {"ok", "output"})  # reply shape unchanged
        self.assertEqual(self.head(), self.c)

    def test_sha_not_on_origin_main_is_refused(self):
        local_only = self.commit("unpushed")
        code, body = self.deploy(f"&sha={local_only}")
        self.assertFalse(body["git"]["ok"])
        self.assertIn("not on origin/main", body["git"]["output"])
        self.assertEqual(self.head(), self.a)

    def test_malformed_sha_is_refused_without_moving(self):
        for bad in (self.b[:7], self.b.upper(), "main", "x" * 40):
            code, body = self.deploy(f"&sha={bad}")
            self.assertFalse(body["git"]["ok"], bad)
            self.assertIn("40-character", body["git"]["output"])
        self.assertEqual(self.head(), self.a)

    def test_box_already_past_the_pin_is_reported_not_ok(self):
        self.deploy("")  # box now at c
        code, body = self.deploy(f"&sha={self.b}")
        self.assertFalse(body["git"]["ok"])
        self.assertEqual(body["git"]["head"], self.c)
        self.assertIn("not deployed as pinned", body["git"]["output"])

    def test_deploy_all_pins_cumulus_and_checks_its_head(self):
        calls = []
        real_run = subprocess.run

        def fake_run(cmd, *a, **kw):
            if cmd and cmd[0] == "ssh":
                calls.append(cmd[-1])
                return subprocess.CompletedProcess(cmd, 0, f"HEAD={self.b}\n", "")
            return real_run(cmd, *a, **kw)

        with mock.patch.object(self.api.subprocess, "run", side_effect=fake_run):
            r = self.client.get(f"/admin/deploy-all?job=none&sha={self.b}",
                                headers={"X-API-Token": TOKEN})
        body = r.get_json()
        self.assertTrue(body["cirrus"]["ok"], body)
        self.assertEqual(body["cirrus"]["head"], self.b)
        self.assertTrue(body["cumulus"]["ok"], body)
        self.assertIn(f"git merge --ff-only {self.b}", calls[0])
        self.assertIn(f"merge-base --is-ancestor {self.b} origin/main", calls[0])
        self.assertNotIn("git pull", calls[0])

    def test_cumulus_reporting_another_head_is_not_ok(self):
        with mock.patch.object(self.api.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, f"HEAD={self.c}\n", "")):
            ok, out = self.api._cumulus_pull(self.b)
        self.assertFalse(ok)
        self.assertIn("not the pinned", out)

    def test_cumulus_never_gets_a_malformed_sha(self):
        with mock.patch.object(self.api.subprocess, "run") as run:
            ok, out = self.api._cumulus_pull("abc; rm -rf ~")
            self.assertFalse(ok)
            run.assert_not_called()

    def test_deploy_all_skips_cumulus_when_the_pinned_cirrus_pull_fails(self):
        with mock.patch.object(self.api, "_cumulus_pull") as cum:
            r = self.client.get("/admin/deploy-all?job=none&sha=" + "0" * 40,
                                headers={"X-API-Token": TOKEN})
            cum.assert_not_called()
        body = r.get_json()
        self.assertFalse(body["cirrus"]["ok"])
        self.assertIsNone(body["cumulus"]["ok"])

    def test_deploy_all_without_sha_keeps_the_old_cumulus_command(self):
        with mock.patch.object(self.api.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, "HEAD=abc1234\n", "")) as run:
            ok, out = self.api._cumulus_pull(None)
        self.assertTrue(ok)
        self.assertEqual(run.call_args[0][0][-1],
                         "cd /home/buddy/cirrus-digest && git pull --ff-only 2>&1 && "
                         "python3 runtime_config.py --account cumulus-research && "
                         "echo HEAD=$(git rev-parse --short HEAD)")


if __name__ == "__main__":
    unittest.main()
