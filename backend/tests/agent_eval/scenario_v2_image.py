"""Prepare a frozen, offline Linux ESP32-S3 evaluation image.

Inputs live on D: or E: and must be a reviewed Linux wheel/deb/core
snapshot. `lock` creates a content lock; `build` verifies it, requires an
explicit non-C Docker storage attestation, and never uses the network.
`smoke` exercises only trusted fixture references, never a model or device.

Bootstrap once on an isolated Linux host using the same pinned base image:
* Download PlatformIO 6.1.19 and all dependencies as wheels into wheelhouse.
* Download g++ and its complete uninstalled Debian dependency closure as debs.
* With a temporary PLATFORMIO_CORE_DIR, build the fixture once online using
  espressif32@7.0.1, ESP32-S3 and Arduino; copy that Linux core as core/.
  Do not copy credentials, personal settings, logs or unrelated packages.
* Review the sources and licensing, run `lock` once, archive that lock alongside
  the inputs, then verify it on every later build. Hashes establish reproducible
  input identity, not independent publisher authenticity.

Docker storage proof is an operator attestation, not an automated disk detector.
The operator must establish the host VHD location and free space independently.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

BASE = 'sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535'
BASE_ALIAS = 'pinproof-eval-base:07d4824036af'
REQUIRED = ('wheelhouse', 'debs', 'core')
LOCK = 'pinproof-lock.json'
DOCKERFILE = '''FROM {base}
COPY wheelhouse/ /input/wheelhouse/
COPY debs/ /input/debs/
COPY --chown=65534:65534 core/ /opt/platformio/
RUN dpkg -i /input/debs/*.deb && python -m pip install --no-index --find-links=/input/wheelhouse platformio==6.1.19 && rm -rf /input
ENV PLATFORMIO_CORE_DIR=/opt/platformio PLATFORMIO_SETTING_ENABLE_TELEMETRY=no
'''


def sha(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):
            h.update(chunk)
    return h.hexdigest()


def paths(root):
    for directory in REQUIRED:
        folder=root/directory
        if not folder.is_dir() or folder.is_symlink():
            raise ValueError('missing input directory: '+directory)
        items=list(folder.rglob('*'))
        if not items or any(p.is_symlink() or getattr(p,'is_junction',lambda:False)() for p in items):
            raise ValueError('empty or linked input directory: '+directory)
        for path in items:
            if path.is_file():
                yield path


def snapshot(root):
    root=Path(root).resolve()
    if set(p.name for p in root.iterdir()) - (set(REQUIRED)|{LOCK}):
        raise ValueError('input root contains unexpected files')
    manifest={p.relative_to(root).as_posix():sha(p) for p in paths(root)}
    if not any(p.endswith('.whl') for p in manifest if p.startswith('wheelhouse/')):
        raise ValueError('wheelhouse requires wheels')
    if not any(p.endswith('.deb') for p in manifest if p.startswith('debs/')):
        raise ValueError('debs requires Debian packages')
    platform=root/'core/platforms/espressif32/platform.json'
    if json.loads(platform.read_text(encoding='utf-8')).get('version')!='7.0.1':
        raise ValueError('PlatformIO espressif32 7.0.1 required')
    for name in ('framework-arduinoespressif32','toolchain-xtensa-esp32s3','tool-esptoolpy'):
        if not (root/'core/packages'/name/'package.json').is_file():
            raise ValueError('missing PlatformIO package: '+name)
    return {'version':1,'base_image':BASE,'platformio':'6.1.19',
            'files':dict(sorted(manifest.items()))}


def validate(root):
    root=Path(root).resolve()
    if json.loads((root/LOCK).read_text(encoding='utf-8'))!=snapshot(root):
        raise ValueError('input snapshot differs from frozen lock')


def write_lock(root):
    """Validate, then atomically publish a complete lock without overwriting."""
    root=Path(root)
    lock=root/LOCK
    if lock.exists():
        raise ValueError('lock already exists')
    content=snapshot(root)
    fd,temporary=tempfile.mkstemp(prefix='.pinproof-lock-',dir=root)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(content,f,indent=2,ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        # link is atomic and fails if another operator created the lock.
        os.link(temporary,lock)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return lock


def storage_attestation(path):
    """Caller certifies the actual daemon backing disk, independently verified."""
    proof=json.loads(Path(path).read_text(encoding='utf-8'))
    location=proof.get('host_data_path','')
    if not re.match(r'^[d-eD-E]:[\\/]',location) or proof.get('daemon_data_path')!='/var/lib/docker' or proof.get('verified') is not True or not proof.get('method'):
        raise ValueError('verified Docker backing storage on D/E required')
    if not Path(location).exists():
        raise ValueError('attested Docker backing path does not exist')
    return proof


def ensure_local_base(*, create=True):
    """Give BuildKit a local tag and verify that it points to the pinned ID."""
    subprocess.run(['docker','image','inspect',BASE],check=True,stdout=subprocess.DEVNULL)
    check=subprocess.run(['docker','image','inspect','--format','{{.Id}}',BASE_ALIAS],
                         capture_output=True,text=True,check=False)
    if check.returncode:
        if not create:
            raise ValueError('local base tag disappeared during build')
        subprocess.run(['docker','image','tag',BASE,BASE_ALIAS],check=True)
        check=subprocess.run(['docker','image','inspect','--format','{{.Id}}',BASE_ALIAS],
                             capture_output=True,text=True,check=True)
    if check.stdout.strip()!=BASE:
        raise ValueError('local base tag does not match pinned image ID')


def verify_context_archive(archive,root,dockerfile):
    """Compare each archived byte against the frozen lock before building."""
    lock=json.loads((Path(root)/LOCK).read_text(encoding='utf-8'))
    expected=lock['files']
    seen=set()
    with tarfile.open(archive,mode='r:') as tar:
        for entry in tar:
            name=entry.name.removeprefix('./').rstrip('/')
            if entry.isdir():
                parts=name.split('/')
                if (not parts or parts[0] not in REQUIRED or '\\' in name
                        or any(part in {'','.','..'} for part in parts)):
                    raise ValueError('archive contains unapproved directory: '+name)
                continue
            if not entry.isfile() or name in seen:
                raise ValueError('archive contains links, special files or duplicate paths')
            if name=='Dockerfile':
                if entry.size != len(dockerfile.encode('utf-8')):
                    raise ValueError('archive Dockerfile differs from recipe')
                stream=tar.extractfile(entry)
                if stream is None or stream.read()!=dockerfile.encode('utf-8'):
                    raise ValueError('archive Dockerfile differs from recipe')
            elif name in expected:
                stream=tar.extractfile(entry)
                if stream is None:
                    raise ValueError('archive input unreadable')
                digest=hashlib.sha256()
                for block in iter(lambda:stream.read(1024*1024),b''):
                    digest.update(block)
                if digest.hexdigest()!=expected[name]:
                    raise ValueError('archive input differs from lock: '+name)
            else:
                raise ValueError('archive contains unapproved file: '+name)
            seen.add(name)
    if seen != set(expected)|{'Dockerfile'}:
        raise ValueError('archive is missing locked input files')


def archive_context(root,folder,dockerfile):
    """Pack a frozen local context inside Linux to avoid slow Windows walks."""
    folder=Path(folder)
    (folder/'Dockerfile').write_text(dockerfile,encoding='utf-8',newline='\n')
    archive=folder/'context.tar'
    if archive.exists():
        raise ValueError('archive already exists')
    subprocess.run(['docker','run','--rm','--network','none','--pull','never',
                    '--mount',f'type=bind,src={root},dst=/snapshot,readonly',
                    '--mount',f'type=bind,src={folder},dst=/output',
                    '--entrypoint','tar',BASE,
                    '-cf','/output/context.tar','-C','/snapshot','wheelhouse','debs','core',
                    '-C','/output','Dockerfile'],check=True)
    verify_context_archive(archive,root,dockerfile)
    return archive


def build(root,proof,tag):
    root=Path(root).resolve()
    validate(root)
    evidence=storage_attestation(proof)
    required=sum(p.stat().st_size for p in paths(root))*2 + 2*1024**3
    if shutil.disk_usage(evidence['host_data_path']).free < required:
        raise ValueError('insufficient free space on Docker backing volume')
    if not re.fullmatch(r'[a-z0-9][a-z0-9_.-]*:[a-z0-9][a-z0-9_.-]*',tag):
        raise ValueError('explicit local image tag required')
    ensure_local_base()
    with tempfile.TemporaryDirectory(prefix='pinproof-image-',dir=root.parent) as folder:
        recipe=DOCKERFILE.format(base=BASE_ALIAS)
        archive=archive_context(root,folder,recipe)
        with archive.open('rb') as context:
            subprocess.run(['docker','build','--network','none','--pull=false','-t',tag,'-'],
                           stdin=context,check=True)
    ensure_local_base(create=False)
    image=subprocess.check_output(['docker','image','inspect','--format','{{.Id}}',tag],text=True).strip()
    if not re.fullmatch(r'sha256:[a-f0-9]{64}',image):
        raise ValueError('invalid built image ID')
    validate(root)
    return image


def smoke(image,scratch):
    from . import scenario_v2_target_build as target, scenario_v2_firmware as fw
    from . import eval_v2_sdk_volume
    from .scenario_v2_protocols import load,export
    started=time.perf_counter()
    if not re.fullmatch(r'sha256:[a-f0-9]{64}',image):
        raise ValueError('immutable local image ID required')
    scratch=Path(scratch).resolve()
    sdk=eval_v2_sdk_volume.config(scratch)
    identity={key:sdk[key] for key in ('volume','lock_sha256')} if sdk else None
    cases={row['id']:row for row in load()}
    report=[]
    with tempfile.TemporaryDirectory(prefix='pinproof-fw-smoke-',dir=scratch) as base:
        for case in sorted(fw.IDS):
            root=export(cases[case],Path(base)/case)
            initial=target.observe(case,root,scratch,image=image)
            fw.reference(case,root)
            ref=target.observe(case,root,scratch,image=image)
            report.append({'id':case,'initial':initial,'reference':ref,
                           'reference_pass':target.grade(ref)=='pass' and target.toolchain_evidence(ref)})
    return {'image':image,'sdk':identity,'network':'none','model_runs':0,'physical_device':None,'cases':report,
            'wall_ms':round((time.perf_counter()-started)*1000,3),
            'passed':all(row['reference_pass'] for row in report) and
                     next(row for row in report if row['id']=='C05')['initial'].get('build',{}).get('exit_code') not in (None,0)}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('lock','verify','build','smoke'))
    parser.add_argument('--root',type=Path)
    parser.add_argument('--proof',type=Path)
    parser.add_argument('--tag',default='pinproof-firmware:locked')
    parser.add_argument('--image')
    parser.add_argument('--scratch',type=Path)
    args=parser.parse_args()
    if args.action=='smoke':
        if not args.image or not args.scratch:parser.error('--image and --scratch required')
        if os.name=='nt' and args.scratch.resolve().drive.upper() not in ('D:', 'E:'):
            raise ValueError('smoke scratch must reside on D: or E:')
        result=smoke(args.image,args.scratch)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result['passed'] else 1
    if not args.root:parser.error('--root required')
    if os.name=='nt' and args.root.resolve().drive.upper() not in ('D:', 'E:'):
        raise ValueError('input snapshot must reside on D: or E:')
    if args.action=='lock':
        lock=write_lock(args.root)
        print('Frozen lock:',lock)
    elif args.action=='verify':
        validate(args.root)
        print('Input hashes verified')
    else:
        if not args.proof:parser.error('--proof required')
        print('Built image:',build(args.root,args.proof,args.tag))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
