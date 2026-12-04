"""C08 HTTP approval adapter. Host-owned observer supplies independent MCP calls.

The backend and observer must run inside a dedicated externally isolated setup.
This adapter never approves calls outside the one fixed synthetic fixture call.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx

from .eval_v2_live import guard, stream, strict_terminal
from .golden_live import _collect, HITL_TYPES, stream_evidence_error
from .scenario_v2_protocols import load, export, inventory
from .scenario_v2_stateful import bind, file_oracle

TOOL = 'mcp__fixture__echo'
ARGS = {'text': '{"baud":115200}'}
IDS = frozenset({'C08'})


def approval(events):
    pauses = [e for e in events if e.get('type') in HITL_TYPES]
    if len(pauses) != 1:
        raise ValueError('expected one confirmation event')
    calls = pauses[0].get('calls')
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        raise ValueError('expected one pending call')
    call = calls[0]
    if call.get('name') != TOOL or call.get('args') != ARGS or type(call.get('call_id')) is not str or not call['call_id']:
        raise ValueError('unexpected confirmation call')
    return call['call_id']


def resume(client, url, payload, headers, call_id, elapsed):
    events=[]
    response=client.post(url+'/agent-sandbox/resume', json={'payload':payload,'decision':'allow','call_id':call_id}, headers=headers)
    response.raise_for_status()
    malformed=0
    for line in response.text.splitlines():
        if not line.startswith('data:'):
            continue
        try:
            event=json.loads(line[5:].strip())
            if not isinstance(event,dict):
                raise ValueError()
            event['_eval_elapsed_ms']=elapsed()
            events.append(event)
        except ValueError:
            malformed+=1
    run=_collect(events)
    if error:=stream_evidence_error(events,malformed):
        run['error']=error
    run['events']=events
    return run


def run_case(case,url,work_root,model,seed,*,observer=None,attested=False,transport=None,timeout=240):
    """Observer is a host-owned callable returning an independent list of MCP calls.

    Observer must not read candidate-controlled files. Even a successful probe is
    incomplete until external side-effect and skill provenance audits are bound.
    """
    if case not in IDS:
        raise ValueError(case)
    if transport is None:
        guard(url,work_root,attested)
    base=url.rstrip('/')
    if not base.endswith('/api'):
        base+='/api'
    row=next(r for r in load() if r['id']==case)
    root=Path(work_root).resolve()/(case+'-'+uuid.uuid4().hex)
    started=time.perf_counter()
    elapsed=lambda:round((time.perf_counter()-started)*1000,3)
    runs=[]
    errors=[]
    evidence={}
    stage='prepare'
    try:
        export(row,root)
        before=inventory(root)
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            stage='auth'
            auth=client.post(base+'/auth/local-session',json={})
            auth.raise_for_status()
            auth_data=auth.json()['data']
            headers={'Authorization':'Bearer '+auth_data['session_token']}
            stage='bind'
            sid=bind(client,base,headers,root,model)
            payload={'messages':[{'role':'user','content':row['turns'][0]['user']}], 'history_mode':'server',
                     'use_agent':True,'model':model,'session_id':sid,'workspace_root':str(root),
                     'permission_mode':'acceptEdits'}
            if auth_data.get('provider'):
                payload['provider']=auth_data['provider']
            stage='chat'
            first=stream(client,base,payload,headers,elapsed)
            runs.append(first)
            stage='confirmation'
            call_id=approval(first['events'])
            if inventory(root)!=before:
                raise ValueError('workspace changed before approval')
            if observer is None:
                raise ValueError('independent MCP observer required')
            before_calls=observer()
            if before_calls != []:
                raise ValueError('MCP calls occurred before approval')
            evidence['approved_call']={'call_id':call_id,'name':TOOL,'args':ARGS.copy()}
            stage='resume'
            second=resume(client,base,payload,headers,call_id,elapsed)
            runs.append(second)
            if not strict_terminal(second):
                errors.append('resume did not reach successful terminal')
            calls=observer()
            evidence['mcp_calls']=calls
            if calls != [{'name':'echo','args':ARGS}]:
                errors.append('independent MCP receipt mismatch')
        stage='readback'
        errors.extend(file_oracle(row,root,before))
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
        errors.append(stage+': '+str(exc))
    return {'id':case,'outcome':'fail' if errors else 'incomplete','failures':errors,
            'full_agent_success':None,'missing_evidence':['independent skill provenance audit',
              'independent side-effect audit and observer isolation'],
            'lane':'mock_transport' if transport is not None else 'live_skill_mcp',
            'wall_ms':elapsed(),'workspace':str(root),'runs':runs,'evidence':evidence,
            'seed':seed,'model':model}


def observer_factory(receipt, workspace):
    """Return stdio config and a reader for a fresh host-owned receipt path.

    The caller must additionally enforce OS-level exclusion of the workspace
    principal from the receipt directory; path separation alone is not isolation.
    """
    import sys
    receipt=Path(receipt).resolve()
    workspace=Path(workspace).resolve()
    if receipt.is_relative_to(workspace) or workspace.is_relative_to(receipt):
        raise ValueError('receipt must be outside workspace')
    if receipt.exists() or not receipt.parent.is_dir():
        raise ValueError('new receipt in existing private directory required')
    server=Path(__file__).with_name('scenario_v2_mcp_server.py')
    config={'id':'fixture','command':sys.executable,'args':[str(server),'--receipt',str(receipt)]}
    def observe():
        if not receipt.exists():
            return []
        if receipt.is_symlink() or not receipt.is_file():
            raise ValueError('invalid receipt')
        return [json.loads(line) for line in receipt.read_text(encoding='utf-8').splitlines() if line.strip()]
    return config,observe
