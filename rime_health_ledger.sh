#!/bin/bash
# S737: ledger row for Rime (rime-health.timer on cumulus1, :05/:35), so a Rime
# that stops firing is reported overdue (job_status.CADENCE_H "rimehealth").
# Run as ExecStartPost by the drop-in rime-health-ledger.conf, which systemd
# starts only after the Rime check exits 0. A failing Rime fails its unit
# instead, and Skywarden's heartbeat lists failed units.
exec /usr/bin/python3 -c "import sys; sys.path.insert(0, '/home/buddy/cirrus-digest'); import job_status; job_status.record('rimehealth', True, 'Rime check passed')"
