"""Shared application-owned qualification registry; never populated by model output."""
import json
from pathlib import Path


def load_project(project, legacy_path):
    """Use the shared registry when present; legacy files only before migration.

    An absent project in an existing registry is deliberately unqualified. Never
    resurrect approvals from a legacy file after removing a registry entry.
    Task/prompt/contract/model/expiry admission is still enforced at dispatch.
    """
    legacy_path = Path(legacy_path)
    shared = legacy_path.parent / 'model_capabilities.json'
    if shared.exists():
        data = json.loads(shared.read_text())
        if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('projects'), dict):
            raise ValueError('invalid shared model capability registry')
        record = data['projects'].get(project)
    elif legacy_path.exists():
        record = json.loads(legacy_path.read_text())
    else:
        return None
    if record is not None and not isinstance(record, dict):
        raise ValueError('invalid project capability record')
    return record


def foundation_route(task, root):
    """Load an explicitly migrated council route from the existing registry."""
    record = load_project('foundation:' + task, Path(root) / 'config' / 'foundation_capabilities.json')
    if record is None:
        return None
    if record.get('enabled') is not True:
        raise ValueError('foundation route disabled; review required')
    return record


def contract_digest(record, root):
    """Bind reviews to the installed caller/parser code, not just its prompt."""
    import hashlib
    files = record.get('contract_files')
    if not isinstance(files, dict) or not files:
        raise ValueError('missing foundation contract')
    root = Path(root).resolve()
    for name, digest in files.items():
        path = (root / name).resolve()
        if root not in path.parents or path.suffix != '.py':
            raise ValueError('invalid contract path')
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('foundation contract changed; review required')
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def local_endpoint_creds(route):
    """S710: a route's reviewed local endpoint, as credential overrides.

    `local_endpoints` = {"vllm": {"url": ..., "model": ..., "timeout": ...}} names
    the server a route's local records were qualified on, e.g. the alopecia
    brief's `vllm` is Qwen on CUMULUS2 while CUMULUS1's own `vllm` is GPT-OSS.
    The brief and the renewal both read it here, so they cannot disagree.
    S714: an optional `output_tokens` gives that endpoint's model more output room
    than the caller's max_tokens (see endpoint_output_limit).
    Anything malformed raises ValueError; absent means no override.
    """
    from urllib.parse import urlsplit
    spec = route.get('local_endpoints', {})
    if not isinstance(spec, dict):
        raise ValueError('invalid local endpoints')
    out = {}
    for provider, e in spec.items():
        if (provider != 'vllm' or not isinstance(e, dict)
                or not {'url', 'model', 'timeout'} <= set(e) <= {'url', 'model', 'timeout', 'output_tokens'}):
            raise ValueError('invalid local endpoint')
        url, model, timeout = e['url'], e['model'], e['timeout']
        tokens = e.get('output_tokens', 1)
        parts = urlsplit(url) if isinstance(url, str) else None
        if (not parts or parts.scheme != 'http' or not parts.hostname or parts.path not in ('', '/')
                or parts.query or parts.fragment or not isinstance(model, str) or not model.strip()
                or type(timeout) not in (int, float) or not 0 < timeout <= 3600
                or type(tokens) is not int or not 0 < tokens <= 65536):
            raise ValueError('invalid local endpoint')
        out.update({provider + '_url': url, provider + '_model': model, provider + '_timeout': timeout})
        if 'output_tokens' in e:
            out[provider + '_output_tokens'] = tokens
    return out


def endpoint_output_limit(provider, creds, max_tokens):
    """S714: the output budget for one call to `provider`.

    A route's local endpoint may set `output_tokens` (local_endpoint_creds): the
    alopecia brief's Qwen judge needed 18,753 tokens, mostly reasoning, to finish
    the 58-item 12-04 week, over the council's 14,000. The call never gets less
    than the caller asked, and every other provider gets exactly max_tokens.
    """
    room = creds.get(provider + '_output_tokens') if provider == 'vllm' else None
    return max(max_tokens, room) if type(room) is int and room > 0 else max_tokens
