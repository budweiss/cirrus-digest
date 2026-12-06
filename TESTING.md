# Running the regression suite

Use a scratch clone with Git history, a disposable HOME, and a test-only Python
3.10+ virtual environment. Install `requirements-test.txt`. Do not run discovery
against live server state or copy credentials into the scratch clone.

From the scratch checkout:

```sh
/path/to/test-venv/bin/python -m unittest discover -p 'test_*.py'
```

The supervisor is a standalone service with its own top-level modules (`tools`,
`ledger`, etc.). Its `load_tests` hook runs its complete suite in a child
interpreter and reports the nested count. This prevents `supervisor/tools.py`
from replacing the application's `tools` package. To run that suite alone:

```sh
PYTHONPATH="$PWD" /path/to/test-venv/bin/python -m unittest discover -s supervisor
```

The historical rollback tests require the repository's Git objects, so a source
archive alone is insufficient. SDK tests need `claude-agent-sdk`; an ordinary
service interpreter without that package is not the full test environment.

Tests use synthetic inputs and mock model calls and sends. HTTP protocol tests
start loopback servers. Containment tests launch their own restricted child
processes, so on macOS do not put the entire suite inside another sandbox-exec
profile: nested sandbox application is denied by macOS. Run those checks through
the supported reviewed execution path. External-network blocking may allow
loopback, but must not block the synthetic HTTP servers.

S714 repairs: discovery no longer leaks a fake runtime_config or HOME from the
morning brief tests; the Brave tests import a private copy with scratch config;
provider tests account for the knowledge-freshness instructions appended to the
system prompt; the dry-run tool test covers the current read/research surface
and still excludes ranking writes, cursor changes, and sends.
