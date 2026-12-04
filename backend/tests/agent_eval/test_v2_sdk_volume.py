"""Safety and identity regressions for a locked external SDK volume."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from . import eval_v2_sdk_volume as sdk, scenario_v2_image


def setup_sdk(tmp_path,monkeypatch):
    source=tmp_path/'source';source.mkdir()
    scratch=tmp_path/'scratch';scratch.mkdir()
    lock=source/'pinproof-lock.json'
    lock.write_text(json.dumps({'version':1,'base_image':scenario_v2_image.BASE,'platformio':'6.1.19',
                                'files':{'core/file':'a'*64}}),encoding='utf-8')
    monkeypatch.setenv('PINPROOF_EVAL_SDK_VOLUME','pinproof-eval-sdk-0123456789ab')
    monkeypatch.setenv('PINPROOF_EVAL_SDK_LOCK',str(lock))
    return scratch,lock


def test_sdk_lock_must_be_outside_candidate_and_named_explicitly(tmp_path,monkeypatch):
    scratch,lock=setup_sdk(tmp_path,monkeypatch)
    config=sdk.config(scratch)
    assert config['expected_files']==1
    with pytest.raises(ValueError):sdk.config(tmp_path)
    monkeypatch.setenv('PINPROOF_EVAL_SDK_VOLUME','some-other-volume')
    with pytest.raises(ValueError):sdk.config(scratch)
    lock.write_text('{}',encoding='utf-8')
    monkeypatch.setenv('PINPROOF_EVAL_SDK_VOLUME','pinproof-eval-sdk-0123456789ab')
    with pytest.raises(ValueError):sdk.config(scratch)


def test_sdk_verification_rejects_changed_content_and_runs_readonly(tmp_path,monkeypatch):
    scratch,lock=setup_sdk(tmp_path,monkeypatch)
    config=sdk.config(scratch)
    expected={'files':1,'lock_sha256':config['lock_sha256'],'uid':65534,'compiler_executable':True}
    calls=[]
    def run(command,**kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0,stdout=json.dumps(expected))
    monkeypatch.setattr(sdk.subprocess,'run',run)
    assert sdk.verify(config,'sha256:'+'a'*64)==expected
    assert '--read-only' in calls[0] and '--network' in calls[0] and 'none' in calls[0]
    assert all('readonly' in calls[0][i+1] for i,x in enumerate(calls[0]) if x=='--mount')
    expected['files']=2
    with pytest.raises(ValueError,match='verification failed'):sdk.verify(config,'sha256:'+'a'*64)
    expected['files']=1
    lock.write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError,match='verification failed'):sdk.verify(config,'sha256:'+'a'*64)


def test_build_invalidated_if_sdk_changes_during_execution(tmp_path,monkeypatch):
    from . import scenario_v2_target_build as target
    config={'volume':'pinproof-eval-sdk-0123456789ab','lock_sha256':'b'*64}
    monkeypatch.setattr(sdk,'config',lambda scratch:config)
    checks=[]
    def verify(_config,_image):
        checks.append(1)
        if len(checks)>1:raise ValueError('modified SDK')
    monkeypatch.setattr(sdk,'verify',verify)
    commands=[]
    def run(command,**_kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0,stdout='{}')
    monkeypatch.setattr(target.subprocess,'run',run)
    result=target.observe('C05',tmp_path,tmp_path,image='sha256:'+'a'*64)
    assert result['status']=='unavailable' and len(checks)==2
    assert any('volume-subpath=platforms,readonly' in str(value) for value in commands[0])
    assert any('volume-subpath=packages,readonly' in str(value) for value in commands[0])


def test_timed_out_sdk_check_removes_only_its_own_container(tmp_path,monkeypatch):
    scratch,_=setup_sdk(tmp_path,monkeypatch)
    config=sdk.config(scratch)
    commands=[]
    def run(command,**_kwargs):
        commands.append(command)
        if command[1]=='run':raise subprocess.TimeoutExpired(command,300)
        return SimpleNamespace(returncode=0,stdout='')
    monkeypatch.setattr(sdk.subprocess,'run',run)
    with pytest.raises(ValueError,match='timed out'):sdk.verify(config,'sha256:'+'a'*64)
    assert commands[1]==['docker','rm','-f',commands[0][commands[0].index('--name')+1]]
