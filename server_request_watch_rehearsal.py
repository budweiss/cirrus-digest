"""S716 isolated scheduler acceptance: deny all networking and subprocesses."""
import io
import json
from pathlib import Path
import socket
import subprocess
import time
import unittest
from unittest.mock import patch

from server_request_watch import atomic_json
import test_server_request_watch

if __name__ == '__main__':
    start = time.time()
    suite = unittest.defaultTestLoader.loadTestsFromModule(test_server_request_watch)
    stream = io.StringIO()
    with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden in offline rehearsal')), \
         patch.object(subprocess, 'run', side_effect=AssertionError('subprocess forbidden in offline rehearsal')):
        result = unittest.TextTestRunner(stream=stream).run(suite)
    report = {'started_at':start,'finished_at':time.time(),'tests':result.testsRun,
              'failures':len(result.failures),'errors':len(result.errors),
              'passed':result.wasSuccessful(),'network_disabled':True,
              'subprocess_disabled':True,'fixture_only':True}
    output = Path(__file__).resolve().parent/'logs/server-request-watch-rehearsal.json'
    atomic_json(output,report)
    print(json.dumps(report))
    raise SystemExit(0 if report['passed'] else 1)
