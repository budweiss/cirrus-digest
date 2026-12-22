import io
import hashlib
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cloudflared_signed as mac
import cloudflared_update as updater


class SignedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.live = root / "signed"
        self.ops = updater.Fake(root)
        self.ops.bin = root / "brew"
        self.ops.bin.write_text("v1.0.1")
        self.ops.restart = Mock()
        for key, value in dict(ROOT=root, LIVE=self.live, release=Mock(return_value=("1.0.2", "", "")),
                               stage=Mock(side_effect=lambda f, t, p: p.write_text("new")),
                               probe=Mock(return_value=True)).items():
            ctx = patch.object(mac, key, value)
            ctx.start()
            self.addCleanup(ctx.stop)

    def attempt(self, *votes, state=None):
        verify = Mock(side_effect=[(ok, "") for ok in votes])
        return mac.update(self.ops, state or {}, None, "", verify, updater.vt)

    def test_promote_and_keep_backup(self):
        self.live.write_text("old")
        self.assertEqual(self.attempt(True)[0], 0)
        self.assertEqual(self.live.read_text(), "new")
        self.assertEqual((mac.ROOT / "previous").read_text(), "old")
        self.ops.restart.assert_called_once()

    def test_blocked_candidate_keeps_service_and_is_not_repeated(self):
        mac.probe.return_value = False
        code, row = self.attempt()
        self.assertEqual((code, row["result"]), (1, "probe-failed"))
        self.assertEqual(self.attempt(state=row)[1]["result"], "skipped")
        mac.probe.assert_called_once()
        self.ops.restart.assert_not_called()
        self.assertFalse(self.live.exists())

    def test_first_and_subsequent_rollback(self):
        self.assertEqual(self.attempt(False, True)[1]["result"], "rolled-back")
        self.assertFalse(self.live.exists())
        self.assertEqual(self.ops.bin.read_text(), "v1.0.1")
        self.live.write_text("old")
        self.assertEqual(self.attempt(False, False)[1]["result"], "ROLLBACK-FAILED")
        self.assertEqual(self.live.read_text(), "old")

    def test_missing_peer_no_install(self):
        self.ops.peer = False
        self.assertEqual(self.attempt()[1]["result"], "deferred")
        mac.stage.assert_not_called()
        self.ops.restart.assert_not_called()


class TrustTest(unittest.TestCase):
    def test_mismatch_or_bad_signature_never_executes_candidate(self):
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as f:
            f.addfile(tarfile.TarInfo("cloudflared"))
        with patch.object(mac.subprocess, "run") as execute:
            with self.assertRaises(ValueError):
                mac.stage(lambda *_: raw.getvalue(), ("1", "", "bogus"), None)
            execute.assert_not_called()
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w:gz") as f:
            item = tarfile.TarInfo("cloudflared")
            item.size = 1
            f.addfile(item, io.BytesIO(b"x"))
        digest = "sha256:" + hashlib.sha256(raw.getvalue()).hexdigest()
        with tempfile.TemporaryDirectory() as d, patch.object(mac.subprocess, "run", side_effect=OSError) as call:
            with self.assertRaises(OSError):
                mac.stage(lambda *_: raw.getvalue(), ("1", "", digest), Path(d)/"binary")
            call.assert_called_once()
            self.assertIn("--check-notarization", call.call_args.args[0])


class ReleaseTest(unittest.TestCase):
    """release() decides what may be downloaded; SignedTest replaces it with a stand-in."""
    def read(self, **change):
        base = "https://github.com/cloudflare/cloudflared/releases/download/2026.11.2/cloudflared-darwin-arm64.tgz"
        asset = {"name": "cloudflared-darwin-arm64.tgz", "browser_download_url": base, "digest": "sha256:" + "a" * 64}
        asset.update({k: change.pop(k) for k in list(change) if k in asset})
        return mac.release(lambda url: json.dumps(dict({"tag_name": "2026.11.2", "assets": [asset]}, **change)), "r"), base

    def test_stable_release_is_accepted(self):
        got, url = self.read()
        self.assertEqual(got, ("2026.11.2", url, "sha256:" + "a" * 64))

    def test_anything_else_is_refused(self):
        for change in ({"prerelease": True}, {"draft": True}, {"tag_name": "v1.2.3"}, {"tag_name": "2026.11.3"},
                       {"browser_download_url": "https://evil.example/x.tgz"}, {"digest": "md5:abc"}, {"digest": None},
                       {"name": "cloudflared-darwin-amd64.tgz"}, {"assets": []}):
            with self.subTest(change), self.assertRaises(ValueError):
                self.read(**change)
