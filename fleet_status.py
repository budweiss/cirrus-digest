"""Small read-only health contract shared by Skywarden and CIRRUS watchdog."""
import json
import time
from pathlib import Path

PATH=Path('/home/buddy/model-serving/fleet/state-v2/status.json')


def check(path=PATH,now=None):
    now=time.time() if now is None else now
    try:
        data=json.loads(Path(path).read_text())
        if not 0 <= now-data['observed'] <= 180:
            return {'ok':False,'reason':'fleet controller heartbeat stale'}
        # S497: pass through what the controller already reports (fresh data only), so
        # the CIRRUS watchdog can name a stuck job and warn before a qualification lapses.
        # The ok/reason verdict that Skywarden shares is unchanged.
        # S787: the controller's own reason too (worker, error, short detail), so the
        # watchdog can say "gpt-oss not loaded on cumulus1" instead of "controller down".
        errs=[{k:str(e.get(k,''))[:80] for k in ('worker','error','detail') if k in e}
              for e in (data.get('errors') or [])[:5] if isinstance(e,dict)]
        extra={'unsettled':data.get('unsettled') or [],'qualifications':data.get('qualifications') or [],
               'errors':errs}
        if not isinstance(data['workers'], list) or len(data['workers'])!=2 or data.get('ok') is not True:
            return dict(extra,ok=False,reason='fleet controller reports degraded resources or unresolved pilot')
        return dict(extra,ok=True,reason='both workers observed; production recovery remains with Skywarden')
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return {'ok':False,'reason':'fleet controller status missing or unreadable'}

if __name__=='__main__':print(json.dumps(check()))
