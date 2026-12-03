"""Content-free, owning-host media attempt events; overlapping usage, never extra calls."""
import json
import math
import os
import time
import uuid
from pathlib import Path


def request_id():
    return uuid.uuid4().hex


def record(root, request, event, attempt, cap=0, outcome='unknown', finish=None, *, metrics=None):
    """Best effort only: telemetry cannot alter inference or retry semantics."""
    try:
        if len(request) != 32 or any(c not in '0123456789abcdef' for c in request):
            return False
        if event not in ('attempt_start', 'attempt_end', 'request_end'):
            return False
        row = {'version': 1, 'ts': time.time(), 'request_id': request,
               'event': event, 'attempt': int(attempt), 'requested_output_cap': int(cap),
               'outcome': outcome if outcome in ('accepted', 'rejected', 'error', 'exhausted', 'unknown') else 'unknown'}
        if finish in ('stop', 'length', 'tool_calls', 'content_filter'):
            row['finish_reason'] = finish
        for key in ('input_tokens', 'output_tokens', 'wall_seconds'):
            value = (metrics or {}).get(key)
            if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                row[key] = value
        path = Path(root) / 'out' / 'media-attempts.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            raw = (json.dumps(row, separators=(',', ':')) + '\n').encode()
            if os.write(fd, raw) != len(raw):
                return False
        finally:
            os.close(fd)
        return True
    except Exception:
        return False
