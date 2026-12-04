"""Verify a host-owned, read-only Docker SDK volume against its frozen lock."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from pathlib import Path

DRIVER = r'''
import hashlib,json,os
from pathlib import Path
root=Path('/sdk'); raw=Path('/input/lock.json').read_bytes(); lock=json.loads(raw)
expected={k.removeprefix('core/'):v for k,v in lock['files'].items() if k.startswith('core/')}
seen={}
for path in root.rglob('*'):
    if path.is_symlink(): raise ValueError('linked SDK path')
    if path.is_dir():
        if not os.access(path,os.R_OK|os.X_OK): raise ValueError('inaccessible SDK directory')
    elif path.is_file():
        h=hashlib.sha256()
        with path.open('rb') as f:
            for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
        seen[path.relative_to(root).as_posix()]=h.hexdigest()
    else: raise ValueError('special SDK file')
if not expected or seen!=expected: raise ValueError('SDK differs from frozen lock')
compiler=root/'packages/toolchain-xtensa-esp32s3/bin/xtensa-esp32s3-elf-g++'
if not os.access(compiler,os.X_OK): raise ValueError('compiler not executable')
print(json.dumps({'files':len(seen),'lock_sha256':hashlib.sha256(raw).hexdigest(),
                  'uid':os.getuid(),'compiler_executable':True}))
'''


def config(scratch):
    """Return optional explicitly named SDK configuration or fail closed."""
    from . import scenario_v2, scenario_v2_image
    volume=os.environ.get('PINPROOF_EVAL_SDK_VOLUME')
    lock=os.environ.get('PINPROOF_EVAL_SDK_LOCK')
    if not volume and not lock:
        return None
    if not volume or not re.fullmatch(r'pinproof-eval-sdk-[a-f0-9]{12}',volume) or not lock:
        raise ValueError('explicit evaluator SDK volume and lock required')
    raw_path=Path(lock)
    path=raw_path.resolve(strict=True)
    if (raw_path.is_symlink() or not path.is_file() or ',' in str(path) or '\n' in str(path)
            or path.is_relative_to(Path(scratch).resolve())
            or path.is_relative_to(scenario_v2.ROOT) or (os.name=='nt' and path.drive.upper() not in {'D:','E:'})):
        raise ValueError('SDK lock must be outside candidate and source directories on D/E')
    raw=path.read_bytes()
    data=json.loads(raw)
    if (not isinstance(data,dict) or data.get('version')!=1 or data.get('base_image')!=scenario_v2_image.BASE
            or data.get('platformio')!='6.1.19' or not isinstance(data.get('files'),dict)):
        raise ValueError('invalid frozen SDK lock')
    core={k:v for k,v in data['files'].items() if k.startswith('core/')}
    if not core or any(not re.fullmatch(r'[a-f0-9]{64}',str(v)) for v in core.values()):
        raise ValueError('invalid SDK file hashes')
    return {'volume':volume,'lock':str(path),'lock_sha256':hashlib.sha256(raw).hexdigest(),
            'expected_files':len(core)}


def verify(sdk, image):
    """Verify every file in a restricted, offline, read-only container."""
    name='pinproof-sdk-verify-'+uuid.uuid4().hex
    cmd=['docker','run','--rm','--name',name,'--network','none','--pull','never','--read-only',
         '--cap-drop','ALL','--security-opt','no-new-privileges','--user','65534:65534',
         '--tmpfs','/tmp:rw,nosuid,nodev,size=128m',
         '--mount',f"type=volume,source={sdk['volume']},target=/sdk,readonly",
         '--mount',f"type=bind,source={sdk['lock']},target=/input/lock.json,readonly",
         '--entrypoint','python',image,'-I','-B','-c',DRIVER]
    try:
        proc=subprocess.run(cmd,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=300)
        result=json.loads(proc.stdout)
        if (proc.returncode!=0 or result!={'files':sdk['expected_files'],'lock_sha256':sdk['lock_sha256'],
                                          'uid':65534,'compiler_executable':True}):
            raise ValueError('SDK verification mismatch')
        if hashlib.sha256(Path(sdk['lock']).read_bytes()).hexdigest()!=sdk['lock_sha256']:
            raise ValueError('SDK lock changed during verification')
        return result
    except subprocess.TimeoutExpired:
        try:subprocess.run(['docker','rm','-f',name],capture_output=True,timeout=15,check=False)
        except (OSError,subprocess.TimeoutExpired):pass
        raise ValueError('SDK volume verification timed out') from None
    except (OSError,KeyError,TypeError,ValueError):
        raise ValueError('SDK volume verification failed') from None
