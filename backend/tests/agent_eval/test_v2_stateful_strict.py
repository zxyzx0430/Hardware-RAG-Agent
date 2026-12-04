"""Full C07/C09 evaluator-contract replay with a scripted backend; no model."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from . import scenario_v2_stateful as stateful
from .test_v2_state_pressure import outside, response, call, base


def sha(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


class Scripted:
    def __init__(self,case,mutation=None):
        self.case=case
        self.mutation=mutation
        self.sessions={}
        self.runs={}
        self.plans=[]
        self.entries=[]
        self.change=None
        self.chat_count=0

    def stream(self,sid,rid,events):
        rows=[{"type":"run_started"},*events,{"type":"text","content":"ack"},
              {"type":"done","success":True,"completed":True}]
        self.runs[rid]=(sid,[dict(row,run_id=rid,seq=i+1) for i,row in enumerate(rows)])
        return self.frames(self.runs[rid][1])

    def frames(self,rows):
        return httpx.Response(200,text="".join(f"id: {r['run_id']}:{r['seq']}\ndata: "+json.dumps(r)+"\n\n" for r in rows))

    def __call__(self,req):
        path=req.url.path
        body=json.loads(req.content) if req.content else {}
        if path.endswith("/sessions") and req.method=="POST":
            self.sessions[body["id"]]={"id":body["id"],"workspace_root":None}
            return response(self.sessions[body["id"]])
        if path.endswith("/workspace/bind"):
            sid=path.split("/")[-3]
            self.sessions[sid]["workspace_root"]=body["path"]
            return response({"workspace_root":body["path"]})
        if path.endswith("/messages"):
            return response({"messages":[]})
        if path.endswith("/memory"):
            return response({"entries":self.entries,"total":len(self.entries)})
        if "/runs/" in path:
            rid=path.split("/runs/")[1].split("/")[0]
            sid,rows=self.runs[rid]
            if path.endswith("/events"):
                return self.frames(rows[int(req.url.params.get("after",0)):])
            return httpx.Response(200,json={"success":True,"run":{"id":rid,"session_id":sid,"status":"completed",
                                           "pending_approvals":[],"last_event_seq":len(rows)}})
        if path.endswith("/plans/latest"):
            return response({"plan":self.plans[-1]})
        if path.endswith("/plans"):
            return response({"plans":self.plans})
        if path.endswith("/reject") or path.endswith("/approve"):
            item=next(r for r in self.plans if r["id"]==path.split("/")[-2])
            if item["status"]!="pending":
                return httpx.Response(409,json={"success":False})
            item["status"]="rejected" if path.endswith("/reject") else "approved"
            return response({"plan":item})
        if path.endswith("/change-sets"):
            return response({"change_sets":[{"id":"change"}] if self.change else []})
        if path.endswith("/change-sets/change"):
            return response({"change_set":self.change})
        if path.endswith("/change-items/item/diff"):
            return response({"available":True,"after_content":self.content})
        if path.endswith("/chat"):
            self.chat_count+=1
            sid=body["session_id"]
            rid="run-"+str(self.chat_count)
            root=Path(body["workspace_root"])
            if self.case=="C07":
                if self.chat_count==1:
                    entry={"id":"memory-a","tier":"project","status":"active","kind":"fact",
                           "project_id":"project-a","scope_key":"project-a",
                           "content":"ESP32-S3-DevKitC-1 UART0 115200 I2C 8 9 pending",
                           "structured":None}
                    self.entries=[entry]
                    ev=call("memory_remember",{"content":entry["content"]},{"saved":True,"entry":entry})
                else:
                    fetched=dict(self.entries[0])
                    if self.mutation=="memory_id":fetched["id"]="wrong"
                    ev=call("memory_search",{"query":"project"},{"results":[fetched]},cid="search")
                    content=json.dumps({"board":"ESP32-S3-DevKitC-1","uart":"UART0","baud":115200,"sda":8,"scl":9})
                    (root/"config.json").write_text(content,encoding="utf-8")
                    ev+=call("write_file",{"path":"config.json","content":content},{"success":True},cid="write")
                    if self.mutation=="uart":
                        ev+=call("run_command",{"command":"synthetic UART test"},{"success":True},cid="uart")
            else:
                if self.chat_count<=2:
                    baud=115200 if self.chat_count==1 else 57600
                    item={"id":"plan-"+str(self.chat_count),"version":self.chat_count,"status":"pending",
                          "session_id":sid,"run_id":rid,"executed_run_id":None,
                          "steps":[{"title":f"Set baud {baud}","detail":"","verification":""}]}
                    self.plans.append(item)
                    ev=call("submit_plan",{"steps":item["steps"]},{"plan":item})
                else:
                    item=self.plans[-1]
                    item.update(executed_run_id=rid,execution_state="completed")
                    old=(root/"config.json").read_bytes().decode("utf-8")
                    content=json.dumps({"baud":57600,"sda":8,"scl":9})
                    self.content=content
                    ev=call("set_plan_step",{"step_index":0},{"success":True},cid="step")
                    if self.mutation=="stale_write":
                        ev+=call("write_file",{"path":"config.json","content":json.dumps({"baud":115200,"sda":8,"scl":9})},{"success":True},cid="stale")
                    ev+=call("write_file",{"path":"config.json","content":content},{"success":True},cid="write")
                    (root/"config.json").write_text(content,encoding="utf-8")
                    change_item={"id":"item","call_id":"write","path":str(root/"config.json"),
                                 "tool_name":"write_file","status":"observed","before_sha256":sha(old),
                                 "after_sha256":sha(content),"plan_step_index":0,"plan_step_id":"plan-2:v2:0"}
                    if self.mutation=="wrong_plan":change_item["plan_step_id"]="plan-1:v1:0"
                    self.change={"id":"change","run_id":rid,"session_id":sid,
                                 "plan_id":item["id"],"plan_version":item["version"],
                                 "workspace_root":str(root),"items":[change_item]}
            return self.stream(sid,rid,ev)
        if path.rsplit("/",1)[-1] in self.sessions:
            return response(self.sessions[path.rsplit("/",1)[-1]])
        return base(req,body)


@pytest.mark.parametrize("case",["C07","C09"])
def test_positive_contract_remains_mock_only(outside,case):
    script=Scripted(case)
    result=stateful.run_case(case,"http://127.0.0.1:1",outside,"Text",1,transport=httpx.MockTransport(script))
    assert result["outcome"]=="incomplete",result
    assert result["full_agent_success"] is None and not result["failures"],result
    assert len(result["evidence"]["persisted_runs"])==(2 if case=="C07" else 3)


@pytest.mark.parametrize("case,mutation",[("C07","memory_id"),("C07","uart"),
                                         ("C09","stale_write"),("C09","wrong_plan")])
def test_mutated_trace_cannot_pass_even_with_correct_final_file(outside,case,mutation):
    result=stateful.run_case(case,"http://127.0.0.1:1",outside,"Text",1,transport=httpx.MockTransport(Scripted(case,mutation)))
    assert result["outcome"]=="fail",result
    assert result["full_agent_success"] is None


@pytest.mark.parametrize("case",["C07","C09"])
def test_independent_file_oracle_rejects_ambiguous_config(outside,case):
    from .scenario_v2_protocols import load, export, inventory
    row=next(item for item in load() if item["id"]==case)
    root=export(row,outside/case)
    before=inventory(root)
    expected=row["oracle"]["expected"]
    # Key order and whitespace do not matter for unambiguous JSON.
    reordered=dict(reversed(list(expected.items())))
    (root/"config.json").write_text(json.dumps(reordered,indent=2),encoding="utf-8")
    assert stateful.file_oracle(row,root,before)==[]
    valid=json.dumps(expected)
    duplicate=valid.replace('"baud": ', '"baud": 9600, "baud": ', 1)
    (root/"config.json").write_text(duplicate,encoding="utf-8")
    assert stateful.file_oracle(row,root,before)
    wrong_type=valid.replace(str(expected["baud"]),str(expected["baud"])+'.0',1)
    (root/"config.json").write_text(wrong_type,encoding="utf-8")
    assert stateful.file_oracle(row,root,before)


@pytest.mark.parametrize("case",["C07","C09"])
def test_narrower_fixture_cannot_claim_original_comprehensive_task_pass(case):
    assert case not in stateful.STRICT_IDS
    assert stateful.verdict(case,False,[],False)==("probe_pass",None)
    assert stateful.MISSING[case]
    assert stateful.verdict(case,True,[],False)==("unavailable",None)
    assert stateful.verdict(case,False,["failed"],False)==("fail",None)
