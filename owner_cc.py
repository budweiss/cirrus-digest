"""owner_cc.py (S747) -- Buddy's cc address for client sends.

The address lives in config/owner.json on each box (mode 600, git-ignored), never in source:
source files holding it beside a client's identity are closed to Claude by the privacy hook.
Same rule as snowbrief/bill_snow_weekly.py's resolve_cc() (S746).
"""
import json
import re
from pathlib import Path

_MAILBOX = re.compile(r"[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"'.]+")


def resolve(override, digest_dir):
    """The cc for a live send: `override` (a test-set CC) or the box file's address under
    `digest_dir`. Raises unless the result is exactly one plausible mailbox, so a client send
    never goes out without Buddy copied."""
    cc = override or json.loads((Path(digest_dir) / "config" / "owner.json").read_text()).get("email")
    if not isinstance(cc, str) or not _MAILBOX.fullmatch(cc.strip()):
        raise RuntimeError("no usable owner cc address")
    return cc.strip()
