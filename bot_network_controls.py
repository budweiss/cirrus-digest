"""Deterministic private-chat controls; no raw evidence, LLM or shell input."""
import json
import fcntl
import os
from pathlib import Path
import re
import subprocess

COMMANDS={'/netstatus','/incidents','/controls','/block','/pause','/resume'}
HOSTS={'R':'cirrus','1':'cumulus1','2':'cumulus2'}
CACHE=Path.home()/'Library/Application Support/network-controls-telegram'


def once(message_id, command, action):
    if type(message_id) is not int or message_id<=0:return 'Missing message identity; no action taken.'
    CACHE.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (CACHE/'lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        path=CACHE/'requests.json'
        try:
            ledger=json.loads(path.read_text()) if path.exists() else {}
            if not isinstance(ledger,dict):raise ValueError()
            key=str(message_id)
            if key in ledger:
                previous=ledger[key]
                return previous['reply'] if previous['command']==command else 'Message identity conflict; no action taken.'
            def save():
                tmp=path.with_suffix('.tmp')
                with tmp.open('w') as f:
                    os.chmod(tmp,0o600);json.dump(ledger,f);f.flush();os.fsync(f.fileno())
                tmp.replace(path)
            ledger[key]={'command':command,'reply':'Previous request outcome is uncertain. Check /controls before sending a new command.'}
            save()
            reply=action();ledger[key]['reply']=reply;save();return reply
        except Exception:return 'Control request needs local review; no automatic retry. Check /controls.'


def request(host, args):
    base='/usr/local/lib/china-egress-monitor/network_controls.py'
    if host=='cirrus':command=['sudo','-n','/opt/homebrew/bin/python3',base]+args
    else:
        command=['ssh','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=10']
        if host=='cumulus2':
            command+=['-i',str(Path.home()/'.ssh/china_egress_cumulus2'),'-o','IdentitiesOnly=yes',host,'control '+' '.join(args)]
        else:command += [host,'sudo -n /usr/bin/python3 '+base+' '+' '.join(args)]
    try:
        p=subprocess.run(command,capture_output=True,text=True,timeout=55)
        data=json.loads(p.stdout)
        # Backend is root-owned and exports only its sanitized contract.
        if not isinstance(data,dict):raise ValueError()
        return data
    except Exception:return {'error':'host_control_unavailable'}


def render(data):
    if 'error' in data:return 'Refused: '+data['error'].replace('_',' ')+'.'
    if 'incidents' in data:
        return data['host']+':\n'+('\n'.join(x['id']+' — '+x['application'] for x in data['incidents']) or 'No identified Python incidents available.')
    if 'actions' in data:
        return data['host']+':\n'+('\n'.join(x['id']+' — '+x['kind']+' '+x['phase']+' ('+x['incident']+')' for x in data['actions']) or 'No manual controls recorded.')
    if 'healthy' in data:return data['host']+': monitoring '+('healthy' if data['healthy'] else 'needs attention')+'; controls '+('enabled' if data['controls_enabled'] else 'not enabled')+'.'
    if 'preview' in data:return data['preview']
    return data.get('action','')+': '+data.get('result','unknown').replace('_',' ')+'. Standing China blocking remains enabled.'


def handle(message, chat_id, allowed_id, call=request):
    if (message.get('from',{}).get('id')!=allowed_id or chat_id!=allowed_id
            or message.get('chat',{}).get('id')!=allowed_id
            or message.get('chat',{}).get('type')!='private'):
        return 'Network controls require your authorized private bot chat.'
    parts=message.get('text','').strip().split()
    if not parts or parts[0] not in COMMANDS:return 'Unknown network command.'
    verb=parts[0][1:]
    if verb in ('netstatus','incidents','controls'):
        if len(parts)!=1:return 'This command takes no arguments.'
        return '\n\n'.join(render(call(h,[verb])) for h in HOSTS.values())[:3900]
    valid=(len(parts) in (2,3) and re.fullmatch(r'[R12]'+('A' if verb=='resume' else 'I')+r'[a-f0-9]{10}',parts[1])
           and (len(parts)==2 or (verb=='resume' and parts[2]=='confirm')))
    if not valid:return 'Use /'+verb+' <'+('action' if verb=='resume' else 'incident')+' ID>'+(' [confirm]' if verb=='resume' else '')+'. Get IDs with /incidents or /controls.'
    action=lambda:render(call(HOSTS[parts[1][0]],[verb]+parts[1:]))
    if verb=='resume' and len(parts)==2:return action()
    return once(message.get('message_id'),' '.join(parts),action)
