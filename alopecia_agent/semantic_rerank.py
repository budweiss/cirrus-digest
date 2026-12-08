"""One bounded, network-disabled relevance pass on CUMULUS1. JSON stdin/stdout."""
import ctypes
import ctypes.util
import hashlib
import json
import os
from pathlib import Path
import socket
import sys

ROOT = Path.home() / 'model-serving/notebook-semantic'


def network_off():
    lib = ctypes.CDLL(ctypes.util.find_library('seccomp') or 'libseccomp.so.2')
    lib.seccomp_init.argtypes = [ctypes.c_uint32]; lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]; lib.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(0x7fff0000)
    if not ctx: raise RuntimeError('network_guard_failed')
    try:
        for name in (b'socket', b'connect', b'bind', b'listen', b'sendto', b'sendmsg'):
            number = lib.seccomp_syscall_resolve_name(name)
            if number < 0 or lib.seccomp_rule_add(ctx, 0x50001, number, 0):
                raise RuntimeError('network_guard_failed')
        if lib.seccomp_load(ctx): raise RuntimeError('network_guard_failed')
    finally:
        lib.seccomp_release(ctx)


def main():
    if socket.gethostname().split('.')[0] != 'cumulus1': raise RuntimeError('wrong_host')
    # Initialize the owned GPU before denying sockets; no request has been read.
    sys.path.insert(0,str(ROOT/'python'))
    import torch
    torch.cuda.init()
    network_off()
    data = json.loads(sys.stdin.read(100000))
    query, texts = data['query'], data['texts']
    if (not isinstance(query,str) or not 1<=len(query)<=200 or not isinstance(texts,list)
            or not 1<=len(texts)<=20 or any(not isinstance(t,str) or len(t)>2000 for t in texts)):
        raise RuntimeError('invalid_packet')
    # Prove the privacy guard before model loading; even a dependency cannot connect out.
    try:
        socket.socket(socket.AF_INET,socket.SOCK_STREAM)
    except PermissionError:
        pass
    else:
        raise RuntimeError('network_guard_not_enforced')
    os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_TELEMETRY='1',
                      TOKENIZERS_PARALLELISM='false',DO_NOT_TRACK='1')
    manifest=json.loads((ROOT/'manifest.json').read_text())
    for name, expected in manifest['files'].items():
        if Path(name).name != name:raise RuntimeError('invalid_model_path')
        h=hashlib.sha256()
        with (ROOT/'weights'/name).open('rb') as f:
            for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
        if h.hexdigest()!=expected:raise RuntimeError('model_file_drift')
    sys.path.insert(0,str(ROOT/'python'))
    import torch
    import transformers
    if transformers.__version__!=manifest['transformers']:raise RuntimeError('library_drift')
    if not torch.cuda.is_available():raise RuntimeError('local_gpu_unavailable')
    torch.set_num_threads(2)
    tokenizer=transformers.AutoTokenizer.from_pretrained(ROOT/'weights',local_files_only=True,trust_remote_code=False)
    model=transformers.AutoModelForSequenceClassification.from_pretrained(ROOT/'weights',local_files_only=True,
                  trust_remote_code=False,torch_dtype=torch.float16).to('cuda').eval()
    scores=[]
    with torch.inference_mode():
        for start in range(0,len(texts),4):
            batch=[[query,t] for t in texts[start:start+4]]
            inputs=tokenizer(batch,padding=True,truncation=False,return_tensors='pt')
            if inputs['input_ids'].shape[1]>1024:raise RuntimeError('token_limit')
            inputs={k:v.to('cuda') for k,v in inputs.items()}
            logits=model(**inputs,return_dict=True).logits.view(-1).float()
            scores.extend(torch.sigmoid(logits).cpu().tolist())
    print(json.dumps({'scores':scores,'network_disabled':True,
          'model_sha256':hashlib.sha256(json.dumps(manifest,sort_keys=True,ensure_ascii=False).encode()).hexdigest()}))


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        # Never print the request, model input or arbitrary exception text.
        print(json.dumps({'error':'local_reranker_failed','exception_type':type(exc).__name__}))
        raise SystemExit(1)
