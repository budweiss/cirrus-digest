"""S747: each Bill report refuses to send when Buddy's cc is unusable, and passes it when it is.
Scratch DIGEST_DIR and a forbidden/fake subprocess only (T32): no live file, no real send."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
for sub in ("hoa_leads", "newdev", "samleads"):
    sys.path.insert(0, str(HERE / sub))
import hoa_monitor as H        # noqa: E402
import bill_newdev_weekly as N  # noqa: E402
import bill_sam_weekly as S    # noqa: E402

OK = types.SimpleNamespace(returncode=0, stdout="", stderr="")


class Wiring(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def owner(self, email):
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "owner.json").write_text(json.dumps({"email": email}))

    def hoa(self):
        (self.root / "creds.json").write_text("{}")
        lead = {"url": "https://example.invalid/lead", "title": "t", "summary": "s"}
        with patch.object(H, "CC", None), patch.object(H, "DIGEST_DIR", self.root), \
             patch.object(H, "CREDS_PATH", self.root / "creds.json"), \
             patch.object(H, "gather_x", return_value=[lead]), patch.object(H, "gather_web", return_value=[]), \
             patch.object(H, "load_seen", return_value=set()), patch.object(H, "save_seen"), \
             patch.object(H, "council_filter", return_value=[lead]), \
             patch.object(H, "_resolve_url", side_effect=lambda u, *a, **k: u), \
             patch.object(H, "compose", return_value="body"), \
             patch.object(H.sys, "argv", ["hoa_monitor.py"]), patch.object(H, "_rec") as rec, \
             patch.object(H.subprocess, "run", return_value=OK) as run:
            H.main()
        return run, rec

    def test_hoa_refuses_without_cc_and_passes_it_with(self):
        run, rec = self.hoa()
        run.assert_not_called()
        self.assertEqual(rec.call_args.args, (False, False, "send failed"))
        self.owner("owner@example.invalid")
        run, rec = self.hoa()
        self.assertEqual(run.call_args.kwargs["env"]["CC_EMAIL"], "owner@example.invalid")

    def test_newdev_refuses_without_cc_and_passes_it_with(self):
        with patch.object(N, "CC", None), patch.object(N, "DIGEST_DIR", self.root), \
             patch.object(N.subprocess, "run", return_value=OK) as run:
            self.assertFalse(N._send("body", attach=False))
            run.assert_not_called()
            self.owner("owner@example.invalid")
            with patch("send_guard.mark_sent", return_value=True):
                self.assertTrue(N._send("body", attach=False))
            self.assertEqual(run.call_args.kwargs["env"]["CC_EMAIL"], "owner@example.invalid")

    def test_sam_refuses_without_cc_and_passes_it_with(self):
        with patch.object(S, "CC", None), patch.object(S, "DIGEST_DIR", self.root), \
             patch.object(S.subprocess, "run", return_value=OK) as run:
            self.assertFalse(S._send("subject", "body"))
            run.assert_not_called()
            self.owner("owner@example.invalid")
            self.assertTrue(S._send("subject", "body"))
            self.assertEqual(run.call_args.kwargs["env"]["CC_EMAIL"], "owner@example.invalid")


if __name__ == "__main__":
    unittest.main()
