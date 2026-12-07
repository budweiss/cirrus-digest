"""Passive owner-local final-answer capture. Never invokes a model or sends data."""
import fcntl, hashlib, json, os, socket, time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo
MODELS={'cirrus':'qwen3.8:27b','cumulus1':'gpt-oss:120b'}

def capture(request,evidence,answer,model,endpoint,*,base=None,host=None,expected_model=None):
    host=host or socket.gethostname().lower().split('.')[0]
    if host not in MODELS or not isinstance(model,str) or not model or model!=(expected_model or MODELS[host]):return 'unverified_model'
    allowed={'127.0.0.1','localhost','::1'} | ({'192.168.100.10'} if host=='cumulus1' else set())
    url=urlparse(endpoint)
    if url.scheme!='http' or url.hostname not in allowed or url.username or url.password:return 'unverified_endpoint'
    if not all(isinstance(x,str) for x in (request,evidence,answer)) or not request.strip() or not answer.strip():return 'empty'
    wire=json.dumps({'request':request,'evidence':evidence,'answer':answer})
    if len(wire.encode())>12000:return 'oversize'
    base=base or Path.home()/'model-quality';queue=base/'queue'
    queue.mkdir(parents=True,exist_ok=True,mode=0o700);os.chmod(base,0o700);os.chmod(queue,0o700)
    day=datetime.now(ZoneInfo('America/New_York')).date().isoformat()
    with (queue/'lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        # Bound passive capture independently of the unchanged two-review limit.
        if len(list(queue.glob(day+'-*.json')))>=32:return 'capture_limit'
        key=hashlib.sha256(wire.encode()).hexdigest()
        path=queue/(day+'-'+key+'.json')
        if path.exists():return 'duplicate'
        packet={'request':request,'evidence':evidence,'answer':answer,'created':time.time(),
                'inference_host':host,'owner_host':host,'model':model,'verified_local':True,'kind':'bot_ask'}
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as f:json.dump(packet,f)
    return 'captured'
