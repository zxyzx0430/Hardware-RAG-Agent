import json
import httpx
import pytest
from . import scenario_v2_skill_mcp as adapter
from .test_v2_state_pressure import outside


def event(call_id='c1', name=adapter.TOOL, args=None):
    return {'type':'tool_confirm_required','calls':[{'call_id':call_id,'name':name,'args':adapter.ARGS if args is None else args}]}


def test_exact_single_call_only():
    assert adapter.approval([event()]) == 'c1'
    for events in ([], [event(args={'text':'different'})], [event(name='mcp__other__echo')], [event(call_id='')], [event(),event()]):
        with pytest.raises(ValueError):
            adapter.approval(events)


def test_resume_and_independent_receipt(outside, monkeypatch):
    calls=[]
    roots=[]
    def bind(client,url,headers,root,model):
        roots.append(root)
        return 'test-session'
    monkeypatch.setattr(adapter,'bind',bind)
    monkeypatch.setattr(adapter,'stream',lambda *a: {'events':[event()]})
    def handle(request):
        if request.url.path.endswith('/auth/local-session'):
            return httpx.Response(200,json={'data':{'session_token':'synthetic'}})
        assert request.url.path.endswith('/agent-sandbox/resume')
        body=json.loads(request.content)
        assert body['call_id']=='c1' and body['decision']=='allow'
        calls.append({'name':'echo','args':adapter.ARGS.copy()})
        (roots[-1]/'config.json').write_text(json.dumps({'baud':115200,'sda':8,'scl':9}),encoding='utf-8')
        return httpx.Response(200,text='data: '+json.dumps({'type':'done','success':True,'completed':True})+'\n\n')
    result=adapter.run_case('C08','http://fixture',outside,'mock',1,observer=lambda:list(calls),transport=httpx.MockTransport(handle))
    assert result['outcome']=='incomplete' and result['failures']==[],result
    assert result['full_agent_success'] is None


def test_rejects_call_before_approval(outside,monkeypatch):
    monkeypatch.setattr(adapter,'bind',lambda *args:'test-session')
    monkeypatch.setattr(adapter,'stream',lambda *a:{'events':[event()]})
    requests=[]
    def handle(request):
        requests.append(request.url.path)
        return httpx.Response(200,json={'data':{'session_token':'synthetic'}})
    result=adapter.run_case('C08','http://fixture',outside,'mock',1,observer=lambda:[{'name':'echo','args':adapter.ARGS}],transport=httpx.MockTransport(handle))
    assert result['outcome']=='fail'
    assert not any(path.endswith('/resume') for path in requests)


def test_private_stdio_observer_records_attempts(tmp_path):
    import subprocess
    workspace=tmp_path/'workspace'
    workspace.mkdir()
    receipt=tmp_path/'receipt.jsonl'
    config,observe=adapter.observer_factory(receipt,workspace)
    assert observe()==[]
    process=subprocess.Popen([config['command'],*config['args']],stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding='utf-8')
    try:
        def send(method,params):
            process.stdin.write(json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':params})+'\n')
            process.stdin.flush()
            return json.loads(process.stdout.readline())
        assert send('initialize',{'protocolVersion':'2025-06-18'})['result']['capabilities']=={'tools':{}}
        result=send('tools/call',{'name':'echo','arguments':adapter.ARGS})
        assert result['result']['isError'] is False
        assert observe()==[{'name':'echo','args':adapter.ARGS}]
        result=send('tools/call',{'name':'echo','arguments':{'text':'wrong'}})
        assert result['result']['isError'] is True
        assert len(observe())==2
    finally:
        process.stdin.close()
        process.wait(timeout=5)
    with pytest.raises(ValueError):
        adapter.observer_factory(receipt,workspace)
    with pytest.raises(ValueError):
        adapter.observer_factory(workspace/'receipt',workspace)
