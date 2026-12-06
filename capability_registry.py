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


def selftest():
    """Exercise decision-making functions with explicit inputs/expected outputs."""
    import tempfile

    failures = []

    def check(label, condition):
        if not condition:
            failures.append(label)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config_dir = root / 'config'
        config_dir.mkdir()
        legacy_path = config_dir / 'foundation_capabilities.json'

        # load_project: no shared registry, no legacy file -> None
        check('load_project: absent returns None', load_project('proj', legacy_path) is None)

        # load_project: legacy file only (pre-migration)
        legacy_path.write_text(json.dumps({'enabled': True, 'contract_files': {}}))
        record = load_project('proj', legacy_path)
        check('load_project: legacy record loaded', record == {'enabled': True, 'contract_files': {}})

        # load_project: shared registry present, missing project -> None
        shared_path = config_dir / 'model_capabilities.json'
        shared_path.write_text(json.dumps({'version': 1, 'projects': {'other': {'enabled': True}}}))
        check('load_project: shared present, project absent -> None',
              load_project('proj', legacy_path) is None)

        # load_project: shared registry present, project found
        shared_path.write_text(json.dumps({'version': 1, 'projects': {'proj': {'enabled': True}}}))
        check('load_project: shared record found', load_project('proj', legacy_path) == {'enabled': True})

        # load_project: invalid shared registry (bad version) raises
        shared_path.write_text(json.dumps({'version': 2, 'projects': {}}))
        try:
            load_project('proj', legacy_path)
            failures.append('load_project: bad version should raise')
        except ValueError:
            pass

        # load_project: invalid record type raises
        shared_path.write_text(json.dumps({'version': 1, 'projects': {'proj': 'not-a-dict'}}))
        try:
            load_project('proj', legacy_path)
            failures.append('load_project: invalid record should raise')
        except ValueError:
            pass

        shared_path.unlink()

        # foundation_route: disabled record raises
        legacy_path.write_text(json.dumps({'enabled': False}))
        try:
            foundation_route('task', root)
            failures.append('foundation_route: disabled should raise')
        except ValueError:
            pass

        # foundation_route: enabled record returned
        legacy_path.write_text(json.dumps({'enabled': True, 'contract_files': {}}))
        route = foundation_route('task', root)
        check('foundation_route: enabled record returned', route == {'enabled': True, 'contract_files': {}})

        # foundation_route: absent project -> None
        legacy_path.unlink()
        check('foundation_route: absent -> None', foundation_route('missing-task', root) is None)

        # contract_digest: missing contract_files raises
        try:
            contract_digest({}, root)
            failures.append('contract_digest: missing contract_files should raise')
        except ValueError:
            pass

        # contract_digest: valid file digest matches
        import hashlib
        target = root / 'mod.py'
        target.write_text('print(1)\n')
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        files = {'mod.py': digest}
        result = contract_digest({'contract_files': files}, root)
        expected = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        check('contract_digest: matching digest returns combined hash', result == expected)

        # contract_digest: mismatched digest raises
        try:
            contract_digest({'contract_files': {'mod.py': 'deadbeef'}}, root)
            failures.append('contract_digest: mismatched digest should raise')
        except ValueError:
            pass

        # contract_digest: path escaping root raises
        try:
            contract_digest({'contract_files': {'../escape.py': digest}}, root)
            failures.append('contract_digest: path escape should raise')
        except ValueError:
            pass

        # contract_digest: non-.py suffix raises
        other = root / 'data.json'
        other.write_text('{}')
        try:
            contract_digest({'contract_files': {'data.json': hashlib.sha256(other.read_bytes()).hexdigest()}}, root)
            failures.append('contract_digest: non-.py suffix should raise')
        except ValueError:
            pass

    # local_endpoint_creds: no local_endpoints -> empty dict
    check('local_endpoint_creds: absent -> {}', local_endpoint_creds({}) == {})

    # local_endpoint_creds: valid vllm endpoint
    valid_route = {'local_endpoints': {'vllm': {
        'url': 'http://localhost:8000', 'model': 'qwen', 'timeout': 30}}}
    creds = local_endpoint_creds(valid_route)
    check('local_endpoint_creds: valid endpoint parsed', creds == {
        'vllm_url': 'http://localhost:8000', 'vllm_model': 'qwen', 'vllm_timeout': 30})

    # local_endpoint_creds: valid endpoint with output_tokens
    valid_route_tokens = {'local_endpoints': {'vllm': {
        'url': 'http://localhost:8000', 'model': 'qwen', 'timeout': 30, 'output_tokens': 18753}}}
    creds_tokens = local_endpoint_creds(valid_route_tokens)
    check('local_endpoint_creds: output_tokens included', creds_tokens.get('vllm_output_tokens') == 18753)

    # local_endpoint_creds: invalid provider name raises
    try:
        local_endpoint_creds({'local_endpoints': {'bogus': {
            'url': 'http://localhost:8000', 'model': 'qwen', 'timeout': 30}}})
        failures.append('local_endpoint_creds: invalid provider should raise')
    except ValueError:
        pass

    # local_endpoint_creds: invalid url scheme raises
    try:
        local_endpoint_creds({'local_endpoints': {'vllm': {
            'url': 'https://localhost:8000', 'model': 'qwen', 'timeout': 30}}})
        failures.append('local_endpoint_creds: https scheme should raise')
    except ValueError:
        pass

    # local_endpoint_creds: timeout out of range raises
    try:
        local_endpoint_creds({'local_endpoints': {'vllm': {
            'url': 'http://localhost:8000', 'model': 'qwen', 'timeout': 99999}}})
        failures.append('local_endpoint_creds: bad timeout should raise')
    except ValueError:
        pass

    # endpoint_output_limit: no override -> max_tokens
    check('endpoint_output_limit: no override', endpoint_output_limit('vllm', {}, 14000) == 14000)

    # endpoint_output_limit: override larger than max_tokens -> override wins
    check('endpoint_output_limit: override larger wins',
          endpoint_output_limit('vllm', {'vllm_output_tokens': 18753}, 14000) == 18753)

    # endpoint_output_limit: override smaller than max_tokens -> max_tokens wins
    check('endpoint_output_limit: override smaller loses',
          endpoint_output_limit('vllm', {'vllm_output_tokens': 100}, 14000) == 14000)

    # endpoint_output_limit: non-vllm provider ignores override
    check('endpoint_output_limit: non-vllm ignores override',
          endpoint_output_limit('openai', {'vllm_output_tokens': 18753}, 14000) == 14000)

    if failures:
        for f in failures:
            print('FAIL:', f)
        return False
    print('OK: all capability_registry selftest checks passed')
    return True


if __name__ == '__main__':
    import sys
    if '--selftest' in sys.argv:
        sys.exit(0 if selftest() else 1)
