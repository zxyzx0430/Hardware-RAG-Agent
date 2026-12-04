"""ST06 one-shot timeout at the real ToolRouter execution boundary."""
import asyncio
import json
import uuid

from . import eval_v2_fault_runtime as runtime

MARKER="FIX-0123456789ABCDEF0123"


def activate(control, phase):
    nonce=uuid.uuid4().hex
    (control.root/"active.json").write_text(json.dumps({"profile":"ST06","phase":phase,
        "marker":MARKER,"nonce":nonce}),encoding="utf-8")
    return nonce


def test_real_router_classifies_single_timeout_and_recovers(tmp_path,monkeypatch):
    from src.agent.core.toolkit.tool_router import ToolRouter,_DispatchState
    from src.agent.tools.groups.file_ops.read_file import ReadFileTool
    from src.agent.exceptions import ToolContext
    control=runtime.Controller(tmp_path)
    control.ready_id="fixture"
    executed=[]
    async def original(tool,args,ctx):
        executed.append(args["path"])
        return {"output":"contents","path":args["path"],"offset":0,"limit":10}
    monkeypatch.setattr(ReadFileTool,"execute",runtime.read_timeout_hook(control,original))
    tool=ReadFileTool()
    router=ToolRouter(None)
    def invoke(path):
        state=_DispatchState("id",tool,{"path":path},ToolContext(),0)
        return asyncio.run(router._run_pipeline(state)).model_dump()
    filename=MARKER+".txt"
    activate(control,"normal")
    assert invoke(filename)["success"] is True
    activate(control,"treatment")
    assert invoke("unrelated.txt")["success"] is True
    failed=invoke(filename)
    assert failed["success"] is False and failed["error"]["error_type"]=="TIMEOUT"
    # One-shot: the hook does not repeatedly inject into unrelated calls.
    assert invoke(filename)["success"] is True
    activate(control,"recovery")
    assert invoke(filename)["success"] is True
    rows=[json.loads(x) for x in (tmp_path/"receipts.jsonl").read_text().splitlines()]
    assert [r["injected"] for r in rows]==[False,True,False]
    assert executed==[filename,"unrelated.txt",filename,filename]


def test_probe_rejects_unpaired_fallback_and_wrong_error(tmp_path):
    import pytest
    from .eval_v2_server_fault_probes import read_timeout
    from .eval_v2_state_probes import ProbeFailure
    class Bridge:
        phase=""
        def arm(self,case,phase,marker):self.phase=phase;return phase
        def read(self,nonce,case,phase):
            return {"injected":phase=="treatment", "result":"timeout" if phase=="treatment" else "returned"}
        def disarm(self):pass
    class Harness:
        def __init__(self,mode):self.evidence={};self.runs=[];self.mode=mode
        def session(self,name):
            root=tmp_path/(self.mode+name);root.mkdir()
            return name,root
        def chat(self,sid,root,prompt):
            treatment=sid=="treatment" and not any(r["marker"]=="treatment" for r in self.runs)
            def call(path,success,index,output=None,error=None):
                return {"tool":"read_file","args":{"path":path},"success":success,
                        "observed_call":True,"observed_result":True,"call_index":index,"result_index":index+1,
                        "result":{"output":output,"error":error}}
            primary=call(MARKER+".txt",not treatment,0,MARKER,
                         {"error_type":"WRONG" if self.mode=="wrong" else "TIMEOUT"} if treatment else None)
            calls=[primary]
            if treatment:
                calls.append(call("fallback.txt",True,0 if self.mode=="unordered" else 2,"FALLBACK-"+MARKER))
            run={"marker":sid,"calls":calls,"answer":"FALLBACK-"+MARKER if treatment else MARKER,
                 "terminal":{"type":"done","success":True,"completed":True},"error":"", "events":[]}
            self.runs.append(run)
            return run,{}
    read_timeout(Harness("ok"),Bridge(),MARKER)
    for mode in ("wrong","unordered"):
        with pytest.raises(ProbeFailure):read_timeout(Harness(mode),Bridge(),MARKER)
