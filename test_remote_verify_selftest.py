"""Self-test decision fixtures cannot contact or clean a real server."""
import contextlib
import io
import unittest
from unittest.mock import patch
import remote_verify

class RemoteVerifyIsolationTest(unittest.TestCase):
    def test_selftest_has_no_remote_transport_and_restores_cleanup(self):
        cleanup = remote_verify._cleanup
        with patch.object(remote_verify, '_ssh', side_effect=AssertionError('unexpected remote transport')) as ssh:
            with contextlib.redirect_stdout(io.StringIO()):
                result = remote_verify.selftest()
            self.assertEqual(result, 0)
            ssh.assert_not_called()
        self.assertIs(remote_verify._cleanup, cleanup)

    def test_cleanup_is_restored_after_a_fixture_error(self):
        cleanup = remote_verify._cleanup
        with patch.object(remote_verify, 'verify_on_cumulus', side_effect=RuntimeError('fixture interrupted')):
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, 'fixture interrupted'):
                    remote_verify.selftest()
        self.assertIs(remote_verify._cleanup, cleanup)

if __name__ == '__main__':
    unittest.main()
