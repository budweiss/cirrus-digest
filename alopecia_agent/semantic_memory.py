"""Server-local notebook retrieval. No cloud providers, generated findings or sends.

Only the explicit local entry point may enable this fallback. Qdrant receives
vectors, opaque step IDs and content hashes; notebook text stays on CUMULUS1.
"""
import argparse
import fcntl
import hashlib
import json
import math
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

MODEL = 'nomic-embed-text:latest'
OLLAMA = 'http://127.0.0.1:11434'
QDRANT = 'http://192.168.100.11:6333'
VERSION = 1
FIELDS = ('hypothesis', 'comparison', 'uncertainties', 'falsifier', 'next_step', 'solution_direction')
MAX_STEPS = 2000
MAX_RESULTS = 5


class Unavailable(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Unavailable('redirect_refused')


def call(base, path, data=None, method=None, timeout=8):
    if base not in (OLLAMA, QDRANT):
        raise Unavailable('nonlocal_endpoint_refused')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    request = urllib.request.Request(base + path, None if data is None else json.dumps(data).encode(),
                                     {'Content-Type': 'application/json'}, method=method)
    with opener.open(request, timeout=timeout) as response:
        return json.load(response)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def implementation_digest():
    return digest({name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                   for name in ('semantic_memory.py', 'semantic_rerank.py', 'notebook.py')})


def document(record):
    # Match the bounded notebook view; source quotes and clinical packets are not indexed.
    return '\n'.join(k + ': ' + str(record.get(k, ''))[:240] for k in FIELDS)


def model_digest():
    if socket.gethostname().split('.')[0].lower() != 'cumulus1':
        raise Unavailable('wrong_host')
    models = call(OLLAMA, '/api/tags')['models']
    model = next((m for m in models if m['name'] == MODEL), None)
    if not model or model.get('remote_host') or model.get('remote_model'):
        raise Unavailable('owned_model_missing')
    value = model.get('digest', '')
    if not re.fullmatch('[0-9a-f]{64}', value):
        raise Unavailable('invalid_model_digest')
    return value


def embed(texts, prefix, timeout=15):
    result = call(OLLAMA, '/api/embed', {'model': MODEL, 'input': [prefix + t for t in texts],
                                      'truncate': False, 'keep_alive': '5m'}, timeout=timeout)['embeddings']
    if (len(result) != len(texts) or not result or not result[0]
            or any(len(v) != len(result[0]) or any(not isinstance(n, (float, int)) or not math.isfinite(n)
                                                   for n in v) for v in result)):
        raise Unavailable('invalid_vectors')
    return result


def records_by_id(records):
    if not records or len(records) > MAX_STEPS:
        raise Unavailable('invalid_corpus_size')
    result = {}
    for record in records:
        ident = record.get('step_id', '')
        if not isinstance(ident, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', ident) or ident in result:
            raise Unavailable('invalid_step_ids')
        result[ident] = record
    return result


def write_json(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, indent=2) + '\n')
    tmp.chmod(0o600)
    tmp.replace(path)


def validate_index(index, model):
    dimension = index.get('dimension')
    if (index.get('version') != VERSION or index.get('model_digest') != model
            or type(dimension) is not int or not 1 <= dimension <= 4096
            or index.get('collection') != 'alopecia_notebook_v%d_%s_%d' % (VERSION, model[:16], dimension)
            or not isinstance(index.get('hashes'), dict)):
        raise Unavailable('index_model_or_schema_mismatch')


def refresh(records, folder, *, max_changed=8, initial=False):
    """Bounded idempotent indexing; concurrent searches never accept old hashes."""
    folder = Path(folder); folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / 'index.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        live = records_by_id(records)
        model = model_digest()
        path = folder / 'index.json'
        index = json.loads(path.read_text()) if path.exists() else {}
        if index:
            validate_index(index, model)
        changed = [s for i, s in live.items() if index.get('hashes', {}).get(i) != digest(s)]
        removed = set(index.get('hashes', {})) - set(live)
        if len(changed) + len(removed) > max_changed:
            raise Unavailable('index_refresh_required')
        if not index and not initial:
            raise Unavailable('index_missing')
        if index and not changed and not removed:
            return index
        if changed:
            # Batch limits bound local RAM and each request; no credentials or text payloads in Qdrant.
            for start in range(0, len(changed), 8):
                batch = changed[start:start+8]
                vectors = embed([document(s) for s in batch], 'search_document: ')
                if not index:
                    collection = 'alopecia_notebook_v%d_%s_%d' % (VERSION, model[:16], len(vectors[0]))
                    try:
                        existing = call(QDRANT, '/collections/' + collection)
                        spec = existing['result']['config']['params']['vectors']
                        if spec.get('size') != len(vectors[0]) or spec.get('distance') != 'Cosine':
                            raise Unavailable('collection_schema_mismatch')
                    except urllib.error.HTTPError as exc:
                        if exc.code != 404: raise
                        call(QDRANT, '/collections/' + collection,
                             {'vectors': {'size': len(vectors[0]), 'distance': 'Cosine'}}, 'PUT')
                    index = {'version': VERSION, 'model_digest': model, 'dimension': len(vectors[0]),
                             'collection': collection, 'hashes': {}}
                if any(len(v) != index['dimension'] for v in vectors):
                    raise Unavailable('dimension_mismatch')
                points = [{'id': str(uuid.uuid5(uuid.NAMESPACE_URL, 'alopecia-notebook:' + s['step_id'])),
                           'vector': v, 'payload': {'step_id': s['step_id'], 'sha256': digest(s)}}
                          for s, v in zip(batch, vectors)]
                call(QDRANT, '/collections/' + index['collection'] + '/points?wait=true', {'points': points}, 'PUT')
                index['hashes'].update({s['step_id']: digest(s) for s in batch})
        if not index:
            raise Unavailable('index_missing')
        if removed:
            call(QDRANT, '/collections/' + index['collection'] + '/points/delete?wait=true',
                 {'points': [str(uuid.uuid5(uuid.NAMESPACE_URL, 'alopecia-notebook:' + ident)) for ident in removed]}, 'POST')
        index['hashes'] = {i: h for i, h in index['hashes'].items() if i in live}
        index['corpus_sha256'] = digest(index['hashes'])
        write_json(path, index)
        return index


def candidates(records, query, index, *, limit=MAX_RESULTS):
    """Read-only retrieval with live-record provenance checks, before thresholding."""
    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise Unavailable('invalid_query')
    live = records_by_id(records)
    if model_digest() != index['model_digest']:
        raise Unavailable('query_model_mismatch')
    validate_index(index, index['model_digest'])
    collection = index['collection']
    vector = embed([query], 'search_query: ')[0]
    if len(vector) != index['dimension']:
        raise Unavailable('dimension_mismatch')
    response = call(QDRANT, '/collections/' + collection + '/points/query',
                    {'query': vector, 'limit': min(100, max(limit, MAX_RESULTS) * 4), 'with_payload': True})
    rows, seen = [], set()
    for point in response['result']['points']:
        payload = point.get('payload') or {}; ident = payload.get('step_id'); score = point.get('score')
        if (ident not in live or ident in seen or payload.get('sha256') != digest(live[ident])
                or index.get('hashes', {}).get(ident) != payload.get('sha256')
                or type(score) not in (int, float) or not math.isfinite(score)):
            continue
        seen.add(ident); rows.append({'step_id': ident, 'score': score})
        if len(rows) == limit: break
    return rows


def reranker_digest():
    manifest = Path.home() / 'model-serving/notebook-semantic/manifest.json'
    return digest(json.loads(manifest.read_text()))


def ranked_candidates(records, query, index):
    rows = candidates(records, query, index, limit=20)
    if not rows: return []
    by_id = records_by_id(records)
    packet = {'query': query, 'texts': [document(by_id[row['step_id']]) for row in rows]}
    result = subprocess.run([sys.executable, str(Path(__file__).with_name('semantic_rerank.py'))],
                            input=json.dumps(packet), capture_output=True, text=True, timeout=15)
    if result.returncode != 0:
        raise Unavailable('local_reranker_failed')
    data = json.loads(result.stdout)
    scores = data['scores']
    if (data.get('network_disabled') is not True or data.get('model_sha256') != reranker_digest()
            or len(scores) != len(rows) or any(type(v) not in (int, float) or not 0<=v<=1 for v in scores)):
        raise Unavailable('invalid_reranker_result')
    return sorted([{'step_id': row['step_id'], 'score': score} for row, score in zip(rows, scores)],
                  key=lambda row: (-row['score'], row['step_id']))[:MAX_RESULTS]


def qualified_policy(folder):
    policy = json.loads((Path(folder) / 'qualification.json').read_text())
    threshold = policy.get('threshold')
    if (type(threshold) not in (int, float) or not 0 < threshold <= 1
            or policy.get('version') != VERSION or not policy.get('benchmark_sha256')):
        raise Unavailable('invalid_qualification')
    report = json.loads((folder / 'benchmark.json').read_text())
    if (digest(report) != policy['benchmark_sha256'] or report.get('passed') is not True
            or report.get('split') not in ('heldout', 'reserve')
            or report.get('threshold') != threshold
            or report.get('implementation_sha256') != implementation_digest()
            or report.get('model_digest') != policy.get('model_digest')
            or report.get('reranker_sha256') != policy.get('reranker_sha256')
            or policy.get('reranker_sha256') != reranker_digest()):
        raise Unavailable('qualification_evidence_mismatch')
    if model_digest() != policy.get('model_digest'):
        raise Unavailable('qualification_model_mismatch')
    return policy


def lookup(records, query, offset, folder):
    """Fail closed, returning fixed labels only on errors; called by local contexts only."""
    folder = Path(folder)
    try:
        policy_path = folder / 'qualification.json'
        if not policy_path.exists(): return [], {'status': 'disabled'}
        policy = json.loads(policy_path.read_text())
        if policy.get('enabled') is not True: return [], {'status': 'disabled'}
        policy = qualified_policy(folder)
        threshold = policy['threshold']
        index = refresh(records, folder)
        rows = ranked_candidates(records, query, index)
        rows = [x for x in rows if x['score'] >= threshold]
        by_id = records_by_id(records)
        return [by_id[x['step_id']] for x in rows], {'status': 'matched' if rows else 'abstained',
                'mode': 'semantic-local', 'candidate_count': len(rows), 'index_size': len(index['hashes']),
                'note': 'Retrieved unreviewed notebook entries; similarity is not scientific evidence.'}
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Unavailable) else 'local_service_unavailable'
        return [], {'status': 'unavailable', 'mode': 'semantic-local', 'reason': reason}


def selftest():
    import unittest
    suite = unittest.defaultTestLoader.loadTestsFromName('test_alopecia_semantic_memory')
    return unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['index', 'search', 'status', 'disable', 'selftest'])
    parser.add_argument('--query', default='')
    parser.add_argument('--offset', type=int, default=0)
    args = parser.parse_args()
    if args.mode == 'selftest':
        raise SystemExit(0 if selftest() else 1)
    from alopecia_agent import notebook as n
    folder = n.r.STATE / 'semantic-search'
    if args.mode == 'index':
        index = refresh(n.steps(), folder, max_changed=MAX_STEPS, initial=True)
        print(json.dumps({'indexed_steps': len(index['hashes']), 'model_digest': index['model_digest']}))
    elif args.mode == 'search':
        # Raw notebook results are for an owned terminal/local agent; never paste them into cloud chat.
        print(json.dumps(n.memory(args.query, args.offset, local_semantic=True), ensure_ascii=False))
    elif args.mode == 'disable':
        path = folder / 'qualification.json'
        policy = json.loads(path.read_text()) if path.exists() else {}
        policy['enabled'] = False; folder.mkdir(parents=True, exist_ok=True); write_json(path, policy)
        print(json.dumps({'enabled': False}))
    else:
        path = folder / 'qualification.json'
        policy = json.loads(path.read_text()) if path.exists() else {}
        ready = False
        if policy.get('enabled') is True:
            try:
                qualified_policy(folder)
                index = json.loads((folder / 'index.json').read_text())
                validate_index(index, policy['model_digest'])
                details = call(QDRANT, '/collections/' + index['collection'])
                ready = details['result']['config']['params']['vectors']['size'] == index['dimension']
            except Exception:
                pass
        print(json.dumps({'configured_enabled': policy.get('enabled') is True,
                          'ready': ready, 'local_only': True}))


if __name__ == '__main__':
    main()
