"""Shared, rolling Runrun.it request budget for the local CLI and T3 panel."""
import fcntl, json, math, os, subprocess, tempfile, time
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError

ROOT=Path.home()/'Library/Application Support/t3-vitrio'
CAP=80
MIN_CAP=10
# Optional: only on a computer that shares the count with a server.
SERVER='rr-server.json'

class Limited(Exception): pass
class CounterOffline(OSError): pass

def server(service):
    """SSH alias and program of the optional server. They stay on this computer, outside the code."""
    data=json.loads((ROOT/SERVER).read_text())
    target=[data['host'],data[service]]
    if not all(isinstance(v,str) and v and not v.startswith('-') for v in target): raise ValueError(SERVER)
    return target

def central(payload):
    """SSH command from the local file. Only accounting fields cross the wire."""
    cmd=['/usr/bin/ssh','-F',str(ROOT/'rr-ssh.conf'),'-T','-oBatchMode=yes','-oStrictHostKeyChecking=yes',
         '-oConnectTimeout=3','-oConnectionAttempts=1','-oControlMaster=auto',
         '-oControlPath=~/.ssh/rr-budget-%C','-oControlPersist=90',
         '-oForwardAgent=no','-oClearAllForwardings=yes','-oRequestTTY=no']
    try:
        raw=subprocess.check_output(cmd+server('counter'),input=(json.dumps(payload)+'\n').encode(),
                                    timeout=4,stderr=subprocess.DEVNULL)
        result=json.loads(raw)
        counts=('panel','external','vps','used','available','wait','cap')
        if not all(type(result[k]) is int and result[k]>=0 for k in counts):
            raise ValueError()
        if (result['used']!=sum(result[k] for k in counts[:3]) or
            not MIN_CAP<=result['cap']<=100 or result['available']>result['cap'] or
            type(result['allowed']) is not bool):
            raise ValueError()
    except (OSError,subprocess.SubprocessError,KeyError,ValueError,TypeError) as exc:
        raise CounterOffline('Contador da VPS indisponível') from exc
    if payload.get('take') and not result['allowed']:
        raise Limited()
    data={k:result.get(k) for k in (*counts,'remote')}
    if type(result.get('nextIn')) is int and result['nextIn'] >= 0:
        data['nextIn']=result['nextIn']
    if not payload and 'watch' in result:
        data['watch']=result['watch']
    return data

def shared_budget(take,headers,status,source,limit):
    if take:
        return central({'take':True,'source':source})
    if limit is not None:
        return central({'limit':limit})
    if headers is None:
        return central({})
    values={k.lower():str(v) for k,v in headers.items()
            if k.lower() in ('retry-after','ratelimit-reset','ratelimit-remaining')}
    if status!=429 and 'ratelimit-remaining' not in values:
        return
    try:
        return central({'status':status,'headers':values})
    except CounterOffline:
        # Never turn a completed API write into a retry on a telemetry failure.
        if status==429:
            now=time.time()
            until=max(now+60,deadline(values.get('retry-after'),now),deadline(values.get('ratelimit-reset'),now))
            (ROOT/'cooldown').write_text(str(until))


def deadline(value,now):
    if not value: return 0
    try:
        n=float(value)
        if not math.isfinite(n): return 0
        return n/1000 if n>1e12 else n if n>1e9 else now+max(0,n)
    except ValueError:
        try: return parsedate_to_datetime(value).timestamp()
        except (ValueError,TypeError,OverflowError):
            try: return datetime.fromisoformat(value.replace('Z','+00:00')).timestamp()
            except ValueError: return 0

def budget(*,take=False,headers=None,status=None,source='panel',limit=None):
    if limit is not None and (type(limit)!=int or not MIN_CAP<=limit<=100):
        raise ValueError('Limite inválido')
    if (ROOT/SERVER).is_file():
        cooldown=ROOT/'cooldown'
        until=float(cooldown.read_text()) if cooldown.exists() else 0
        if take and until>time.time(): raise Limited()
        result=shared_budget(take,headers,status,source,limit)
        if result and until>time.time():
            result.update(available=0,wait=max(result['wait'],math.ceil(until-time.time())))
            result['nextIn']=result['wait']
        return result
    ROOT.mkdir(parents=True,exist_ok=True,mode=0o700)
    path=ROOT/'api-budget.json'
    with (ROOT/'api-budget.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        now=time.time()
        data=json.loads(path.read_text()) if path.exists() else {}
        cap=limit if limit is not None else data.get('cap',CAP)
        external=[t for t in data.get('external',[]) if t>now-60]
        hits=[t for t in data.get('hits',[]) if t>now-60]
        until=data.get('until',0)
        reset=data.get('reset',0)
        remote=data.get('remaining') if reset>now else None
        if headers is not None:
            h={k.lower():v for k,v in headers.items()}
            end=deadline(h.get('ratelimit-reset'),now)
            value=h.get('ratelimit-remaining','')
            if value.isdigit():
                remote=min(int(value),remote) if remote is not None else int(value)
                reset=end if end>now else now+60
            if status==429:
                until=max(until,now+60,end,deadline(h.get('retry-after'),now))
                remote=0
                reset=until
        if take:
            if until>now or len(hits)>=cap or (remote is not None and remote<=0):
                raise Limited()
            hits.append(now)
            if source=='cli': external.append(now)
            if remote is not None: remote-=1
        if take or headers is not None or limit is not None:
            with tempfile.NamedTemporaryFile('w',dir=ROOT,delete=False) as tmp:
                json.dump(dict(hits=hits,external=external,cap=cap,until=until,remaining=remote,reset=reset),tmp)
            os.replace(tmp.name,path)
        if len(hits)>=cap: until=max(until,hits[-cap]+60)
        if remote==0: until=max(until,reset)
        available=0 if until>now else min(cap-len(hits),remote if remote is not None else cap)
        next_in=max(0,math.ceil(until-now))
        if not next_in:
            if remote is not None and remote<=cap-len(hits) and remote<cap:
                next_in=math.ceil(reset-now)
            elif hits:
                next_in=math.ceil(hits[0]+60-now)
        return dict(nextIn=next_in,used=len(hits),external=len(external),panel=len(hits)-len(external),cap=cap,available=available,remote=remote,
                    wait=max(0,math.ceil(until-now)))

def guarded(open_request,source='panel'):
    def send(*args,**kwargs):
        budget(take=True,source=source)
        try:
            result=open_request(*args,**kwargs)
        except HTTPError as error:
            budget(headers=error.headers or {},status=error.code)
            raise
        if getattr(result,'headers',None) is not None and isinstance(result.status,int):
            budget(headers=result.headers,status=result.status)
        return result
    return send


def gateway(request, source, timeout, base):
    """Only the VPS authenticates and debits this request. Never retry a write."""
    import io
    from email.message import Message
    from urllib.error import URLError
    from urllib.response import addinfourl
    if not request.full_url.startswith(base + '/') or source not in ('cli', 'panel'):
        raise URLError('Destino ou origem inválida para o gateway.')
    payload = dict(source=source, method=request.get_method(), path=request.full_url[len(base):],
                   data=json.loads(request.data) if request.data else None,
                   if_none_match=request.get_header('If-none-match'))
    wire = (json.dumps(payload, ensure_ascii=False, allow_nan=False) + '\n').encode()
    if len(wire) > 1048576:
        raise URLError('Requisição maior que 1 MiB. Nada enviado.')
    cmd = ['/usr/bin/ssh', '-F', str(ROOT/'rr-gateway.conf'), '-T', '-oBatchMode=yes',
           '-oStrictHostKeyChecking=yes', '-oConnectTimeout=5', '-oConnectionAttempts=1',
           '-oForwardAgent=no', '-oClearAllForwardings=yes', '-oControlMaster=auto',
           '-oControlPath=~/.ssh/rr-gateway-%C', '-oControlPersist=60']
    try:
        r = json.loads(subprocess.check_output(cmd + server('gateway'), input=wire, timeout=min(timeout+6, 55),
                                                stderr=subprocess.DEVNULL))
        status, body = r['status'], r['body']
        if type(status) is not int or not 200 <= status <= 599:
            raise ValueError()
        headers = Message()
        for k,v in r['headers'].items():
            headers[k] = v
        fp = io.BytesIO(json.dumps(body, ensure_ascii=False).encode() if body is not None else b'')
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        raise URLError('Gateway indisponível. Confira o resultado antes de repetir.') from None
    if status >= 300:
        if status >= 500:
            raise URLError(f'Gateway HTTP {status}. Confira o resultado antes de repetir.')
        raise HTTPError(request.full_url, status, 'Gateway', headers, fp)
    response = addinfourl(fp, headers, request.full_url, status)
    if payload['path'].endswith('/download') and isinstance(body, dict):
        response.gateway_sha = body.get('sha256')
    return response
