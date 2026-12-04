"""Source-seal observation and checkpoint verifier negative cases."""
import copy
import json
import uuid
from types import SimpleNamespace
import pytest

from . import eval_v2_fault_runtime as runtime
from .eval_v2_server_fault_probes import validate_checkpoint_evidence
from .eval_v2_state_probes import ProbeFailure

MARKER="FIX-0123456789ABCDEF0123"


def test_hook_only_observes_selected_marker_and_one_seal(tmp_path,monkeypatch):
    from app.api import compaction_archive
    control=runtime.Controller(tmp_path);control.ready_id="test"
    nonce=uuid.uuid4().hex
    (tmp_path/"active.json").write_text(json.dumps({"profile":"ST04","phase":"treatment","marker":MARKER,"nonce":nonce}))
    scope=SimpleNamespace(session_id="session-1")
    monkeypatch.setattr(compaction_archive,"get_compaction_scope",lambda:scope)
    sealed=SimpleNamespace(additional_kwargs={"hwrag_context_checkpoint":{"id":"seal","version":1},
        "hwrag_context_event_refs":[{"batch_id":"b"}]})
    wrapped=runtime.checkpoint_hook(control,lambda *args:sealed)
    assert wrapped(None,[],None,{"s1":"unrelated"},{}) is sealed
    assert not (tmp_path/"receipts.jsonl").exists()
    assert wrapped(None,[],None,{"s1":MARKER},{}) is sealed
    assert wrapped(None,[],None,{"s1":MARKER},{}) is sealed
    rows=(tmp_path/"receipts.jsonl").read_text().splitlines()
    assert len(rows)==1 and json.loads(rows[0])["checkpoint"]["version"]==1
    assert control.checkpoint_scopes[nonce] is scope


def test_checkpoint_rejects_unconfirmed_wrong_identity_missing_source_and_stale_version():
    ref={"batch_id":"b","request_id":"r","sequence":0,"version":1,"content_sha256":"hash"}
    receipt={"sealed":True,"session_id":"s","checkpoint":{"id":"a","version":2},"references":[ref]}
    confirmed={"confirmed":True,"session_id":"s","seal_id":"a","generation":2,
               "references":[ref.copy()]}
    events=[{"content":"early "+MARKER}]
    validate_checkpoint_evidence(receipt,confirmed,"s",events,MARKER,1)
    for field,value in (("confirmed",False),("session_id","other"),("seal_id","wrong"),("generation",1)):
        modified=copy.deepcopy(confirmed);modified[field]=value
        with pytest.raises(ProbeFailure):validate_checkpoint_evidence(receipt,modified,"s",events,MARKER,1)
    with pytest.raises(ProbeFailure):validate_checkpoint_evidence(receipt,confirmed,"s",[],MARKER,1)
    with pytest.raises(ProbeFailure):validate_checkpoint_evidence(receipt,confirmed,"s",[{"content":"other"}],MARKER,1)
    with pytest.raises(ProbeFailure):validate_checkpoint_evidence(receipt,confirmed,"s",events,MARKER,2)
    changed=copy.deepcopy(confirmed);changed["references"][0]["content_sha256"]="altered"
    with pytest.raises(ProbeFailure):validate_checkpoint_evidence(receipt,changed,"s",events,MARKER,1)


def test_checkpoint_orchestration_checks_both_generations(tmp_path,monkeypatch):
    from . import eval_v2_server_fault_probes as probes
    from src.agent.context_guard import DEFAULT_MAX_TOKENS,resolve_context_budget
    monkeypatch.setattr(probes,"window",lambda *args:None)
    monkeypatch.setattr(probes,"pressure_window",lambda:32768)
    monkeypatch.setattr(probes,"token_text",lambda target:("a "*100,100))
    ref={"batch_id":"b","request_id":"r","sequence":0,"version":1,"content_sha256":"hash"}
    class Bridge:
        def arm(self,case,phase,marker):self.phase=phase;return phase
        def read(self,nonce,case,phase):
            version=1 if phase=="treatment" else 2
            return {"nonce":nonce,"sealed":True,"session_id":"treatment","checkpoint":{"id":str(version),"version":version},"references":[ref]}
        def disarm(self):pass
    class Response:
        def __init__(self,version):self.version=version
        def raise_for_status(self):pass
        def json(self):return {"confirmed":True,"session_id":"treatment","generation":self.version,"seal_id":str(self.version),"references":[ref]}
    class Client:
        def get(self,url,headers=None):return Response(1 if url.endswith("treatment") else 2)
    class Harness:
        model="Text";url="http://fixture/api";headers={}
        def __init__(self):self.evidence={};self.runs=[];self.messages={};self.client=Client()
        def session(self,name):
            root=tmp_path/name;root.mkdir();return name,root
        def post(self,path,body):self.messages.setdefault(path,[]).append(body)
        def get(self,path,params=None):
            if "/context-events/" in path:return {"untrusted_history":True,"event":{"content":MARKER}}
            return {"messages":self.messages.get(path,[])}
        def chat(self,sid,root,prompt,**kwargs):
            event={"type":"context_compressing","threshold_tokens":resolve_context_budget("Text",32768,DEFAULT_MAX_TOKENS).token_limit}
            run={"calls":[],"answer":MARKER,"error":"", "events":[event] if sid=="treatment" else [],
                 "terminal":{"type":"done","success":True,"completed":True}}
            self.runs.append(run);return run,{}
    h=Harness()
    probes.repeated_checkpoint(h,Bridge(),MARKER)
    assert h.evidence["confirmed_checkpoints"]["recovery"]["generation"]==2
