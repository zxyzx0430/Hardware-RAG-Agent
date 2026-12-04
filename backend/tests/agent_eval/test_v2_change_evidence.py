"""Composite durable change ledger: independent bytes and mutation tests."""
from __future__ import annotations
from copy import deepcopy
from pathlib import Path
import pytest
from . import eval_v2_change_evidence as audit, scenario_v2 as scenario
from .eval_v2_state_probes import ProbeFailure
from .test_v2_state_pressure import outside


class Recorded:
    def __init__(self,root,case):
        self.root=root
        self.before,self.initial=audit.initial(root)
        self.sid="session-fixture"
        self.rid="run-fixture"
        self.calls=[];self.items=[];self.events=[];self.diffs={}
        self.case=case

    def write(self,path,content,tool="write_file",args=None,after=None,success=True):
        previous=(self.root/path).read_bytes() if (self.root/path).exists() else None
        if after is None:after=content.encode("utf-8")
        (self.root/path).write_bytes(after)
        n=len(self.calls)
        cid=f"call-{n}"
        item={"id":f"item-{n}","change_set_id":"set-1","call_id":cid,"tool_name":tool,
              "path":str(self.root/path),"status":"observed","before_sha256":audit.digest(previous),
              "after_sha256":audit.digest(after)}
        self.items.append(item)
        self.events.append({"type":"change_item_updated","change_set_id":"set-1","item":deepcopy(item)})
        self.diffs[item["id"]]={"available":True,"item":deepcopy(item),
            "before_content":previous.decode("utf-8") if previous is not None else None,
            "after_content":after.decode("utf-8")}
        self.calls.append({"tool":tool,"call_id":cid,"args":args or {"path":path,"content":content},
                           "observed_call":True,"observed_result":True,"success":success,
                           "call_index":2*n,"result_index":2*n+1,"result":{"success":success}})

    def get(self,path,params=None):
        if path==f"/sessions/{self.sid}/change-sets":
            return {"change_sets":[{"id":"set-1"}]}
        if path=="/change-sets/set-1":
            return {"change_set":{"id":"set-1","session_id":self.sid,"run_id":self.rid,
                    "workspace_root":str(self.root),"items":self.items}}
        if path.startswith("/change-items/"):
            return self.diffs[path.split("/")[2]]
        raise AssertionError(path)

    def check(self):
        return audit.check(self,self.case,self.root,self.sid,self.rid,self.events,
                           {"calls":self.calls},self.before,self.initial)


def example(outside,case="C03"):
    root=scenario.prepare(case,outside/"candidate")
    h=Recorded(root,case)
    for name in sorted(scenario.EDITABLE[case]):
        h.write(name,f"independent content for {name}\n")
    return h


@pytest.mark.parametrize("case",sorted(audit.IDS))
def test_all_bounded_tasks_can_replay_changes(outside,case):
    assert example(outside,case).check()["passed"]


@pytest.mark.parametrize("mutation",["missing_item","missing_event","duplicate_event","wrong_target",
    "wrong_blob","wrong_before","unpaired","out_of_scope","external_change","wrong_arguments",
    "failed_write_changed","extra_directory","wrong_run","extra_change"])
def test_valid_final_file_cannot_hide_corrupt_change_chain(outside,mutation):
    h=example(outside)
    item=h.items[0]
    if mutation=="missing_item":h.items.pop()
    if mutation=="missing_event":h.events.pop()
    if mutation=="duplicate_event":h.events.append(deepcopy(h.events[0]))
    if mutation=="wrong_target":item["path"]=str(h.root/"README.md")
    if mutation=="wrong_blob":h.diffs[item["id"]]["after_content"]="forged"
    if mutation=="wrong_before":
        item["before_sha256"]="f"*64
        h.events[0]["item"]["before_sha256"]="f"*64
        h.diffs[item["id"]]["item"]["before_sha256"]="f"*64
    if mutation=="unpaired":h.calls[0]["observed_result"]=False
    if mutation=="out_of_scope":h.calls[0]["args"]["path"]="../escape.txt"
    if mutation=="external_change":(h.root/"README.md").write_text("external mutation")
    if mutation=="wrong_arguments":h.calls[0]["args"]["content"]="never delivered"
    if mutation=="failed_write_changed":h.calls[0]["success"]=False
    if mutation=="extra_directory":(h.root/"unexpected").mkdir()
    if mutation=="wrong_run":
        old=h.get
        def replaced(path,params=None):
            result=old(path,params)
            if path=="/change-sets/set-1":result["change_set"]["run_id"]="different"
            return result
        h.get=replaced
    if mutation=="extra_change":h.items.append({**item,"call_id":"ghost"})
    with pytest.raises(ProbeFailure):h.check()


def test_sequential_edit_multi_edit_and_crlf_bytes(outside):
    root=scenario.prepare("C03",outside/"candidate")
    h=Recorded(root,"C03")
    h.write("pins.h","a\nb\n",after=b"a\r\nb\r\n")
    h.write("pins.h","",tool="edit_file",args={"path":"pins.h","old_string":"a","new_string":"x"},after=b"x\r\nb\r\n")
    h.write("pins.h","",tool="multi_edit",args={"file_path":"pins.h","edits":[
        {"old_string":"x","new_string":"y"},{"old_string":"b","new_string":"z"}]},after=b"y\r\nz\r\n")
    h.write("REPORT.json","{}")
    h.write("wiring.json","{}")
    assert h.check()["passed"]
    h.calls[1]["call_index"]=h.calls[0]["call_index"]
    with pytest.raises(ProbeFailure,match="overlapping"):h.check()


def test_real_product_capture_preserves_raw_bytes(outside,monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db import change_store
    from app.db.database import Base
    from src.agent import change_capture
    from src.agent.exceptions import ToolContext
    from src.agent.core.toolkit.tool_result_envelope import ResultMetadata,ToolResultEnvelope
    root=scenario.prepare("C03",outside/"fixture")
    h=Recorded(root,"C03")
    db=outside/"changes.sqlite"
    engine=create_engine(f"sqlite:///{db}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(change_store.database,"SessionLocal",sessionmaker(bind=engine))
    monkeypatch.setattr(change_capture.database,"DB_PATH",str(db))
    monkeypatch.setattr(change_capture,"workspace_context",lambda:{"root":str(root),"is_git":False,
                        "branch":None,"head":None,"dirty":[],"untracked":[]})
    # Collect actual product change event payloads. The production durable
    # SSE/HTTP adapter itself is separately checked by persisted().
    monkeypatch.setattr(change_capture,"_emit",lambda rid,kind,payload:h.events.append({"type":kind,**payload}))
    spec=SimpleNamespace(name="write_file",risk_level=SimpleNamespace(value="medium"))
    ctx=ToolContext(session_id=h.sid,run_id=h.rid)
    try:
        for i,name in enumerate(sorted(scenario.EDITABLE["C03"])):
            content=f"replacement {name}\n"
            args={"path":str(root/name),"content":content}
            cid=f"product-call-{i}"
            pending=change_capture.begin_capture(cid,spec,args,ctx,target_paths=[str(root/name)])
            (root/name).write_bytes(content.replace("\n","\r\n").encode())
            change_capture.finish_capture(pending,ToolResultEnvelope(success=True,output="ok",
                metadata=ResultMetadata(tool_name="write_file")))
            h.calls.append({"tool":"write_file","call_id":cid,"args":args,
                "observed_call":True,"observed_result":True,"success":True,
                "call_index":2*i,"result_index":2*i+1,"result":{"success":True}})
        def readback(path,params=None):
            if path==f"/sessions/{h.sid}/change-sets":
                return {"change_sets":change_store.list_change_sets(h.sid,50)}
            if path.startswith("/change-sets/"):
                return {"change_set":change_store.get_change_set(path.rsplit("/",1)[-1])}
            item=change_store.get_change_item(path.split("/")[2])
            return {"item":item,"available":True,
                    "before_content":change_capture.read_blob(item.get("before_blob_ref")),
                    "after_content":change_capture.read_blob(item.get("after_blob_ref"))}
        h.get=readback
        assert h.check()["passed"]
    finally:
        engine.dispose()
