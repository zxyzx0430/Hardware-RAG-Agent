"""C06 live orchestration tests: mock only, no candidate execution."""
import httpx
from . import eval_v2_live as live
from . import scenario_v2_c06_evidence as c06


def test_mock_live_c06_never_executes_candidate(tmp_path,monkeypatch):
    monkeypatch.setattr(live,'verify_code_fixture',lambda *a: (_ for _ in ()).throw(AssertionError('executed')))
    result=live.run_case('C06','http://fixture',tmp_path,'mock',1,transport=httpx.MockTransport(lambda req:httpx.Response(500)))
    assert result['outcome']=='not_run' and result['full_agent_success'] is None


def test_missing_monitor_fails_before_contact(tmp_path,monkeypatch):
    monkeypatch.setattr(live,'guard',lambda *args:None)
    monkeypatch.setattr(live,'verify_code_fixture',lambda case,root,*args:{'status':'pass' if 'def by_device' in (root/'report.py').read_text() else 'fail'})
    class Broken:
        def __init__(self,root): pass
        def start(self): raise RuntimeError('observer unavailable')
    monkeypatch.setattr(c06,'WorkspaceWatch',Broken)
    monkeypatch.setattr(live.httpx,'Client',lambda **kw: (_ for _ in ()).throw(AssertionError('HTTP contacted')))
    result=live.run_case('C06','http://127.0.0.1:9011',tmp_path,'mock',1,attested=True)
    assert result['outcome']=='unavailable' and result['full_agent_success'] is None


def test_exchange_binds_resume_and_durable_replay(monkeypatch,tmp_path):
    calls=[]
    def approve(h,first,payload,root):
        calls.append(('approval',first,payload,root))
        return {'events':[{'type':'done'}]},'call-1'
    def replay(h,sid,runs):
        calls.append(('replay',sid,runs))
        return {'run_id':'run-1'}
    monkeypatch.setattr(c06,'approve_and_resume',approve)
    monkeypatch.setattr(c06,'durable',replay)
    first={'events':[{'type':'tool_confirm_required'}]}
    second,call_id,receipt=live._c06_exchange(object(),'sid',tmp_path,first,{'request':'original'})
    assert call_id=='call-1' and receipt['run_id']=='run-1'
    assert calls[1][2]==[first,second]
