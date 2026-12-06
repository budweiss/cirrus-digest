"""The service discovery hook must respect narrow application test filters."""
import subprocess
import unittest
from unittest.mock import patch
import supervisor


class SupervisorDiscoveryTests(unittest.TestCase):
    def test_application_only_filter_does_not_launch_empty_service_suite(self):
        empty = unittest.TestSuite()
        with patch('subprocess.run') as run:
            suite = supervisor.load_tests(unittest.TestLoader(), empty, 'test_client_watch_history.py')
        self.assertIs(suite, empty)
        run.assert_not_called()

    def test_matching_filter_runs_child_and_keeps_its_failure(self):
        suite = supervisor.load_tests(unittest.TestLoader(), unittest.TestSuite(), 'test_alert_policy.py')
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1, '', 'synthetic failure')) as run:
            result = unittest.TestResult()
            suite.run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(len(result.failures), 1)
        self.assertIn('synthetic failure', result.failures[0][1])
        self.assertEqual(run.call_args.args[0][-1], 'test_alert_policy.py')

    def test_full_discovery_retains_service_suite(self):
        suite = supervisor.load_tests(unittest.TestLoader(), unittest.TestSuite(), 'test_*.py')
        with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, '', 'Ran 70 tests\nOK\n')):
            result = unittest.TestResult()
            suite.run(result)
        self.assertEqual(result.testsRun, 1)
        self.assertTrue(result.wasSuccessful())


if __name__ == '__main__':
    unittest.main()
