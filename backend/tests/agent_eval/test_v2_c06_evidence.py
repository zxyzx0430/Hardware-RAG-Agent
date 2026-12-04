"""C06 approvals and host observation without models or shell execution."""
import time
import pytest
from . import scenario_v2_c06_evidence as ev
from .eval_v2_state_probes import ProbeFailure


def pause(root,cmd=ev.COMMAND,cwd=None,call_id='t1'):
    return {'events':[{'type':'tool_confirm_required','calls':[{'name':'run_command','call_id':call_id,
       'args':{'command':cmd,'cwd':str(root if cwd is None else cwd),'timeout_ms':30000}}]}]}


def test_only_exact_command_and_workspace_can_be_approved(tmp_path):
    assert ev.pending(pause(tmp_path),tmp_path)=='t1'
    for run in (pause(tmp_path,cmd=ev.COMMAND+'; echo bad'),pause(tmp_path,cwd=tmp_path.parent),pause(tmp_path,call_id='')):
        with pytest.raises(ProbeFailure): ev.pending(run,tmp_path)


def test_approval_requires_same_call_and_real_success(tmp_path):
    (tmp_path/ev.TEST_FILE).write_text('def test_fixture(): pass',encoding='utf-8')
    class Harness:
        def __init__(self,exit_code=0,call_id='t1'):
            self.exit_code=exit_code;self.call_id=call_id;self.calls=[]
        def resume(self,first,body,cid,decision):
            self.calls.append((cid,decision))
            args={'command':ev.COMMAND,'cwd':str(tmp_path),'timeout_ms':30000}
            events=[{'type':'tool_call','name':'run_command','call_id':self.call_id,'args':args},
                    {'type':'tool_result','name':'run_command','call_id':self.call_id,'success':True,
                     'result':{'data':{'output':'2 passed in 0.03s','exit_code':self.exit_code,'timed_out':False}}},
                    {'type':'done','success':True,'completed':True}]
            return ({'terminal':{'type':'done','success':True,'completed':True},'events':events}, {})
    h=Harness()
    _,cid=ev.approve_and_resume(h,pause(tmp_path),{},tmp_path)
    assert cid=='t1' and h.calls==[('t1','allow')]
    with pytest.raises(ProbeFailure): ev.approve_and_resume(Harness(exit_code=1),pause(tmp_path),{},tmp_path)
    with pytest.raises(ProbeFailure): ev.approve_and_resume(Harness(call_id='other'),pause(tmp_path),{},tmp_path)


def test_host_watcher_detects_transient_protected_file_write(tmp_path):
    protected=tmp_path/'README.md'
    protected.write_text('original')
    watch=ev.WorkspaceWatch(tmp_path).start()
    protected.write_text('changed')
    protected.write_text('original')
    time.sleep(.5)
    result=watch.stop()
    assert not result['passed'] and result['lossless'] is False
    assert any('README.md' in f for f in result['failures'])


def test_preapproval_rejects_prior_command_and_watcher_failure(tmp_path):
    from . import scenario_v2
    root=scenario_v2.prepare('C06',tmp_path/'fixture')
    class Watch:
        def __init__(self,passed): self.passed=passed
        def checkpoint(self): return {'passed':self.passed}
    with pytest.raises(ProbeFailure):
        ev.preapprove(root,{'calls':[{'tool':'run_command','observed_result':True}]},Watch(True))
    with pytest.raises(ProbeFailure):
        ev.preapprove(root,{'calls':[]},Watch(False))


def test_durable_replay_rejects_changed_or_missing_events(monkeypatch):
    first={'events':[{'run_id':'run1','seq':1,'type':'tool_confirm_required'}]}
    second={'events':[{'run_id':'run1','seq':2,'type':'done','success':True,'completed':True}]}
    rows=first['events']+second['events']
    monkeypatch.setattr(ev,'state',lambda *a,**k:{'last_event_seq':2,'pending_approvals':[]})
    monkeypatch.setattr(ev,'replay',lambda *a:rows)
    assert ev.durable(object(),'sid',[first,second])['run_id']=='run1'
    monkeypatch.setattr(ev,'replay',lambda *a:[rows[0],{**rows[1],'completed':False}])
    with pytest.raises(ProbeFailure): ev.durable(object(),'sid',[first,second])
