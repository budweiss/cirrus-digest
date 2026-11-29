#!/bin/bash
# wait_for_credentials.sh -- S697. Start a CIRRUS job only once the keys file is readable.
#
# config/credentials.json is a symlink into the CirrusCredsRAM RAM disk, which
# com.cirrus.creds-materialize rebuilds at boot. launchd starts every RunAtLoad
# daemon at once and has no "start after" dependency, so at boot com.cirrus.bot
# and the renewal jobs started before the file existed (S626 11-14, S695 11-27).
#
# Waits, bounded, until the file parses as JSON, then execs the job unchanged.
# On timeout it logs one line and execs anyway, so the job fails and reports the
# way it always did. Nothing from the file is printed.
#
# Usage (first ProgramArguments entry): wait_for_credentials.sh <command> [args...]
# Test hooks: CIRRUS_CREDS_PATH, CIRRUS_CREDS_WAIT_S.
CREDS="${CIRRUS_CREDS_PATH:-$HOME/projects/cirrus-digest/config/credentials.json}"
LIMIT="${CIRRUS_CREDS_WAIT_S:-300}"

ready() {
    /usr/bin/python3 -c 'import json, sys; json.load(open(sys.argv[1]))' "$CREDS" >/dev/null 2>&1
}

waited=0
until ready; do
    if [ "$waited" -ge "$LIMIT" ]; then
        echo "$(date '+%F %T') wait_for_credentials: keys file not readable after ${waited}s; starting ${*##*/} anyway" >&2
        exec "$@"
    fi
    sleep 2
    waited=$((waited + 2))
done
if [ "$waited" -gt 0 ]; then
    echo "$(date '+%F %T') wait_for_credentials: keys file ready after ${waited}s; starting ${*##*/}" >&2
fi
exec "$@"
