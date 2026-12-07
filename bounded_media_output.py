"""Bounded larger free-form output, with owning-host checkpoints and no new route."""
import hashlib
import json
import time
import signal
import os
import socket
from contextlib import contextmanager
from pathlib import Path

MAX_SECTIONS = 4
MAX_CALLS = 5                 # original + four sections; no nested retries
MAX_RESERVED_OUTPUT = 28672   # 12288 + 4 * 4096, charged before each call
MAX_SECONDS = 1500
SECTIONS = (
    'Direct answer and principal findings',
    'Supporting evidence, details and exact numbers',
    'Limitations, uncertainty and disagreements',
    'Remaining requested details and concluding synthesis',
)


class IncompleteOutput(RuntimeError):
    pass


@contextmanager
def deadline(seconds):
    """Preserve an earlier enclosing alarm; never extend the job deadline."""
    previous = signal.getsignal(signal.SIGALRM)
    prior, interval = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()
    outer_first = prior > 0 and prior <= seconds
    def expired(signum, frame):
        if outer_first and callable(previous):
            previous(signum, frame)
        raise IncompleteOutput('bounded_output_time_limit; partial sections retained')
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, min(prior, seconds) if prior > 0 else seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if prior > 0:
            signal.setitimer(signal.ITIMER_REAL, max(0.000001, prior-(time.monotonic()-started)), interval)


def generate(system, source, task, *, root, complete, truncated, counter):
    key = hashlib.sha256(('bounded-prose-v1\0'+system+'\0'+source).encode()).hexdigest()
    folder = Path(root)/'bounded-output'/key
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/'state.json'
    state = json.loads(path.read_text()) if path.exists() else {
        'version': 1, 'started_at': time.time(), 'calls': 0, 'reserved_output': 0, 'seconds': 0,
        'pending': False, 'mode': 'whole', 'sections': [], 'complete': False}
    def save():
        tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(state));tmp.replace(path)
        receipt = {k: state[k] for k in ('started_at', 'calls', 'reserved_output', 'seconds', 'pending', 'mode', 'complete')}
        receipt.update(updated_at=time.time(), completed_sections=len(state['sections']),
                       call_measurements=state.get('call_measurements', []),
                       max_calls=MAX_CALLS, max_reserved_output=MAX_RESERVED_OUTPUT, max_seconds=MAX_SECONDS)
        target=folder/'receipt.json';temp=target.with_suffix('.tmp')
        temp.write_text(json.dumps(receipt));temp.replace(target)
        # S717: observational review packet stays on C1, where this source lives.
        # Failure to capture never changes production acceptance or its budgets.
        if state['complete'] and socket.gethostname().lower().split('.')[0]=='cumulus1':
            try:
                packet={'request':system,'evidence':source,'answer':state['result'],
                        'inference_host':'cumulus2','created':state['started_at'],
                        'kind':'bounded_media'}
                target=folder/'quality-packet.json';temp=folder/'quality-packet.tmp'
                fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
                with os.fdopen(fd,'w') as f:json.dump(packet,f)
                temp.replace(target);os.chmod(target,0o600)
            except OSError:
                pass
    if state['complete']:
        return state['result']
    if state['pending']:
        raise IncompleteOutput('prior_attempt_interrupted; retained checkpoint requires review')

    def call(instruction, cap):
        if (state['calls'] >= MAX_CALLS or state['reserved_output']+cap > MAX_RESERVED_OUTPUT
                or state['seconds'] >= MAX_SECONDS):
            raise IncompleteOutput('bounded_output_budget_exhausted; partial sections retained')
        metrics = {'stage': 'whole' if state['mode']=='whole' else 'section',
                   'section': 0 if state['mode']=='whole' else len(state['sections'])+1,
                   'cap': cap}
        state.setdefault('call_measurements', []).append(metrics)
        state['calls']+=1;state['reserved_output']+=cap;state['pending']=True;save()
        started=time.monotonic()
        try:
            with deadline(MAX_SECONDS-state['seconds']):
                # Reject instead of discarding input. All text stays on this host.
                if counter(instruction+'\n'+source)+cap+256 > 32768:
                    raise IncompleteOutput('bounded_output_context_limit; input preserved')
                return complete(instruction,source,task,attempts=1,output_start=cap,output_max=cap,measurement=metrics)
        finally:
            metrics['stage_seconds'] = time.monotonic()-started
            state['seconds']+=metrics['stage_seconds'];state['pending']=False;save()

    if state['mode']=='whole':
        try:
            result=call(system,12288)
        except truncated:
            state['mode']='sections';save()
        else:
            state.update(result=result,complete=True);save();return result
    for index in range(len(state['sections']),MAX_SECTIONS):
        instructions=(system+'\nWrite only section %d of %d: %s. '
            'Follow the original task. Do not add recommendations unless requested. '
            'Use only supplied evidence and preserve uncertainty. Avoid repeating other sections. '
            'The complete section plan is: %s.' %
            (index+1,MAX_SECTIONS,SECTIONS[index],'; '.join(SECTIONS)))
        try:
            result=call(instructions,4096)
        except truncated as exc:
            raise IncompleteOutput('section_output_limit; partial sections retained') from exc
        state['sections'].append(result);save()
    result='\n\n'.join('## '+title+'\n\n'+text for title,text in zip(SECTIONS,state['sections']))
    state.update(result=result,complete=True);save()
    return result
