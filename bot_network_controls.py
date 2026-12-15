"""Deterministic private-chat controls; no raw evidence, LLM or shell input."""
import json
from pathlib import Path
import re
import subprocess

COMMANDS={'/netstatus','/incidents','/controls','/block','/pause','/resume'}
HOSTS={'R':'cirrus','1':'cumulus1','2':'cumulus2'}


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
    return render(call(HOSTS[parts[1][0]],[verb]+parts[1:]))
