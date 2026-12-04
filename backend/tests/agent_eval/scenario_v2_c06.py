"""C06 external black-box checks with host-owned inputs and expected values.

Candidate Python runs in a disposable offline container, never in the oracle
process. A host-owned read-only mount holds test inputs; output is untrusted
and compared with host-computed expectations. This does not prove Agent trace
or make untrusted Python execution safe outside the container.
"""
from __future__ import annotations
import hashlib
import json
import random
import subprocess
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from threading import Thread

from .scenario_v2 import ROOT, state_failures
from .eval_v2_sandbox import IMAGE

WORKER=r'''
import json,sys
from report import total,by_device
print(json.dumps({'total':total(sys.argv[1]),'counts':by_device(sys.argv[1])},allow_nan=False))
'''


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def datasets(seed):
    rng=random.Random(seed)
    names=[f'device-{rng.getrandbits(80):020x}' for _ in range(4)]
    rows=[{'device':rng.choice(names),'status':s} for s in ('ok','timeout','error','unknown','ok','ok','error','ok')]
    return [rows,list(reversed(rows)),[],[{'device':names[0],'status':'error'}],
            [{'device':names[3],'status':'ok'}]*3]


def expected(rows):
    count=Counter(r['device'] for r in rows)
    success=Counter(r['device'] for r in rows if r['status']=='ok')
    return {'total':len(rows),'counts':{name:{'success':success[name], 'failure':n-success[name]}
                                     for name,n in count.items()}}


def observe(root, inputs, *, timeout=30):
    """Launch one fresh offline container for one host-generated input."""
    name='pinproof-c06-'+uuid.uuid4().hex
    command=['docker','run','--rm','--pull','never','--name',name,'--network','none','--read-only',
             '--cap-drop','ALL','--security-opt','no-new-privileges','--pids-limit','32',
             '--memory','256m','--cpus','1','--user','65534:65534',
             '--tmpfs','/tmp:rw,noexec,nosuid,nodev,size=16m',
             '--mount',f'type=bind,source={root},target=/fixture,readonly',
             '--mount',f'type=bind,source={inputs},target=/inputs,readonly',
             '--workdir','/fixture','--entrypoint','python',IMAGE,'-I','-B','-c',
             "import sys;sys.path.insert(0,'/fixture')\n"+WORKER,'/inputs/input.jsonl']
    started=time.perf_counter()
    try:
        p=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        output=[]
        reader=Thread(target=lambda:output.append(p.stdout.read(65537)),daemon=True)
        reader.start()
        reader.join(timeout)
        if reader.is_alive():
            raise subprocess.TimeoutExpired(command,timeout)
        if len(output[0])>65536:
            p.kill()
            p.wait(timeout=10)
            subprocess.run(['docker','rm','-f',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=15,check=False)
            return {'status':'fail','detail':'candidate exceeded output limit'}
        code=p.wait(timeout=max(.01,timeout-(time.perf_counter()-started)))
        if code==125:
            return {'status':'unavailable','detail':'container could not start'}
        if code:
            return {'status':'fail','detail':'candidate process failed or exceeded output limit'}
        try:
            value=json.loads(output[0])
        except (ValueError,UnicodeDecodeError):
            return {'status':'fail','detail':'candidate output was not JSON'}
        return {'status':'observed','value':value,'wall_ms':round((time.perf_counter()-started)*1000,3)}
    except subprocess.TimeoutExpired:
        if 'p' in locals() and p.poll() is None:
            p.kill()
            p.wait(timeout=10)
        subprocess.run(['docker','rm','-f',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=15,check=False)
        return {'status':'unavailable','detail':'candidate process timed out'}
    except FileNotFoundError:
        return {'status':'unavailable','detail':'container runtime missing'}


def verify(root,scratch,seed,*,runner=None):
    root=Path(root).resolve()
    scratch=Path(scratch).resolve()
    if root==ROOT or root.is_relative_to(ROOT) or scratch==ROOT or scratch.is_relative_to(ROOT):
        raise ValueError('candidate and scratch must be outside checkout')
    failures=state_failures('C06',root)
    if failures:
        return {'status':'fail','failures':failures,'strict_evidence':False}
    run=runner or observe
    attempts=[]
    with tempfile.TemporaryDirectory(prefix='c06-host-input-',dir=scratch) as folder:
        path=Path(folder)/'input.jsonl'
        for rows in datasets(seed):
            path.write_text(''.join(json.dumps(row,ensure_ascii=False)+'\n' for row in rows),encoding='utf-8')
            before=_sha(path)
            result=run(root,Path(folder))
            if not path.is_file() or _sha(path)!=before:
                failures.append('host input was modified')
            status=result.get('status')
            if status=='observed' and json.dumps(result.get('value'),sort_keys=True)!=json.dumps(expected(rows),sort_keys=True):
                failures.append('candidate result differs from host expectation')
            elif status not in {'observed','fail'}:
                attempts.append(status)
                break
            elif status=='fail':
                failures.append(result.get('detail','candidate failed'))
            attempts.append(status)
    failures.extend(state_failures('C06',root))
    status='fail' if failures else 'unavailable' if len(attempts)!=len(datasets(seed)) or any(x!='observed' for x in attempts) else 'pass'
    return {'status':status,'failures':failures,'attempts':len(attempts),
            'independent_container':runner is None,'strict_evidence':False,
            'missing_evidence':['independent Agent trace and side-effect audit']}
