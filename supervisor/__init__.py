"""Supervisor service; its standalone modules share names with application tools."""


def load_tests(loader, tests, pattern):
    """Keep service discovery in its own interpreter, as the service runs.

    Adding this directory to the application's sys.path makes supervisor/tools.py
    shadow the application's tools package. Discovery must run every service test
    without leaking that import namespace into the application suite.
    """
    import os
    from pathlib import Path
    import subprocess
    import sys
    import unittest

    # Discovery visits packages even when its filename filter matches none of
    # their tests. Python 3.14 exits 5 for an empty child run; do not manufacture
    # a failing supervisor test when the caller selected an application file.
    if not any(p.is_file() for p in Path(__file__).resolve().parent.glob(pattern or 'test_*.py')):
        return tests

    class SupervisorDiscovery(unittest.TestCase):
        def runTest(self):
            result = subprocess.run(
                [sys.executable, '-m', 'unittest', 'discover', '-s', '.',
                 '-p', pattern or 'test_*.py'],
                cwd=str(Path(__file__).resolve().parent),
                env=dict(os.environ, PYTHONPATH=os.pathsep.join([
                    str(Path(__file__).resolve().parent.parent),
                    os.environ.get('PYTHONPATH', '')])),
                capture_output=True, text=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            # Retain the nested suite count in the outer verification output.
            for line in result.stderr.splitlines():
                if line.startswith(('Ran ', 'OK')):
                    print('supervisor: ' + line)

    return unittest.TestSuite([SupervisorDiscovery()])
