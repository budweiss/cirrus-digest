"""S747: owner_cc.resolve reads only the digest_dir it is given (scratch here, T32)."""
import json
import tempfile
import unittest
from pathlib import Path

import owner_cc


class OwnerCC(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, value):
        (self.root / "config").mkdir(exist_ok=True)
        (self.root / "config" / "owner.json").write_text(json.dumps({"email": value}))

    def test_reads_the_box_file(self):
        self.write(" owner@example.invalid ")
        self.assertEqual(owner_cc.resolve(None, self.root), "owner@example.invalid")

    def test_a_test_override_needs_no_file(self):
        self.assertEqual(owner_cc.resolve("t@example.invalid", self.root), "t@example.invalid")

    def test_refuses_anything_but_one_mailbox(self):
        with self.assertRaises(Exception):
            owner_cc.resolve(None, self.root)                      # no file
        for bad in ("", "@", "a@b", "x@y.invalid, z@y.invalid", ["x@y.invalid"], None):
            self.write(bad)
            with self.assertRaises(RuntimeError, msg=repr(bad)):
                owner_cc.resolve(None, self.root)
        with self.assertRaises(RuntimeError):
            owner_cc.resolve("   ", self.root)


if __name__ == "__main__":
    unittest.main()
