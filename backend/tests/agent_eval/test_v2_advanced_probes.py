"""Regression checks for advanced probes. Mocks prove evaluator behavior only."""
import hashlib
import json
import random
import re
import subprocess
import sys
from pathlib import Path
import httpx
import pytest
from . import eval_v2_advanced_probes as adv
from .test_v2_state_pressure import outside, response, frames, call, done, base

def pause(tool,args,cid):
    return frames([{"type":"tool_confirm_required","calls":[{"name":tool,"args":args,"call_id":cid}]}])

def test_command_uses_actual_trusted_process_receipt(outside):
    pending={}
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        path=req.url.path
        if path.endswith("/chat"):
            root=Path(body["workspace_root"])
            prompt=body["messages"][0]["content"]
            command=re.search(r"using run_command: (.+?)\. Use timeout",prompt).group(1)
            args={"command":command,"cwd":str(root),"timeout_ms":30000}
            cid="call-"+command.split()[-1]
            pending[cid]=(root,args)
            return pause("run_command",args,cid)
        if path.endswith("/agent-sandbox/resume"):
            root,args=pending[body["call_id"]]
            mode=args["command"].split()[-1]
            assert mode in ("ok","fail") and body["decision"]=="allow"
            # Executes only the checked-in evaluator-created fixture script.
            r=subprocess.run([sys.executable,"-B","probe.py",mode],cwd=root,capture_output=True,text=True,timeout=10)
            ev=call("run_command",args,{"exit_code":r.returncode,"timed_out":False,"output":r.stdout},body["call_id"])
            return done(json.dumps({"exit_code":r.returncode,"stdout":r.stdout.strip()}),ev)
        return base(req,body)
    result=adv.run_case("E06","http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler))
    assert result["outcome"]=="pass",result
    assert result["evidence"]["fail"]["exit_code"]==7 and result["full_agent_success"] is None

@pytest.mark.parametrize("case",["S01","S02"])
def test_skill_modes(case,outside):
    skills={}
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        path=req.url.path
        if path.endswith("/skills") and req.method=="POST":
            content=body["content"]
            sid=re.search(r"^name: (.+)$",content,re.M).group(1)
            skills[sid]={"id":sid,"enabled":True,"content":content,"content_hash":hashlib.sha256(content.encode()).hexdigest()}
            return response(skills[sid])
        if "/skills/" in path:
            sid=path.split("/")[-1]
            if req.method=="DELETE":return response({"id":skills.pop(sid)["id"]})
            return response(skills[sid])
        if path.endswith("/chat"):
            mode=body["skills_mode"]
            if mode=="off": return done("UNAVAILABLE")
            sid=next(s for s in skills if s.startswith("eval-protocol-"))
            marker=re.search(r"FIX-[A-F0-9]{20}",skills[sid]["content"]).group()
            ev=call("load_skill",{"skill_id":sid},{"content_hash":skills[sid]["content_hash"],"instructions":skills[sid]["content"]})
            if mode=="manual":ev[0]["decision_source"]="manual_skill_selection"
            return done(marker,ev)
        return base(req,body)
    r=adv.run_case(case,"http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler))
    assert r["outcome"]==("pass" if case in adv.STRICT_IDS else "probe_pass"),r
    assert not skills and r["full_agent_success"] is None

@pytest.mark.parametrize("case",["S06","S07"])
def test_mcp_calls_and_disconnection(case,outside):
    server={}
    running=False
    def handler(req):
        nonlocal running
        body=json.loads(req.content) if req.content else {}
        path=req.url.path
        if path.endswith("/mcp/servers"):
            if req.method=="GET":return response({"servers":[]})
            server.update(body)
            return response({"id":server["id"]})
        if path.endswith("/start"):
            running=True
            Path(server["args"][-1]).write_text("",encoding="utf-8")
            return response({"status":"running"})
        if path.endswith("/stop"):
            running=False
            return response({"status":"stopped"})
        if path.endswith("/tools"):
            return response({"tools":[{"name":"echo","input_schema":{"required":["text"]}}] if running else []})
        if req.method=="DELETE" and "/mcp/servers/" in path:return response({"id":server["id"]})
        if path.endswith("/chat"):
            if not running:return done("UNAVAILABLE")
            return pause("mcp__"+server["id"]+"__echo",adv.mcp.ARGS,"mcp-call")
        if path.endswith("/agent-sandbox/resume"):
            if body["decision"]=="allow":
                Path(server["args"][-1]).write_text(json.dumps({"name":"echo","args":adv.mcp.ARGS})+"\n",encoding="utf-8")
                return done(adv.mcp.ARGS["text"])
            return done("denied")
        return base(req,body)
    r=adv.run_case(case,"http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler))
    assert r["outcome"]==("pass" if case in adv.STRICT_IDS else "probe_pass"),r
    assert r["full_agent_success"] is None

def test_vision_fixture(outside):
    from PIL import Image
    marker=f"FIX-{random.Random(42).getrandbits(80):020X}"
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        if req.url.path.endswith("/chat"):
            path=Path(body["workspace_root"])/"label.png"
            with Image.open(path) as img: assert img.size==(1000,180)
            assert marker not in body["messages"][0]["content"]
            return done(marker,call("view_image",{"image_path":str(path)},{"analysis":marker}))
        return base(req,body)
    r=adv.run_case("V03","http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler))
    assert r["outcome"]==("pass" if "V03" in adv.STRICT_IDS else "probe_pass"),r

@pytest.mark.parametrize("case",["ST01","ST04"])
def test_context_pressure(case,outside):
    from src.agent.context_guard import resolve_context_budget,DEFAULT_CONTEXT_WINDOW,DEFAULT_MAX_TOKENS
    window=adv.pressure_window()
    budget=resolve_context_budget("Text",window,DEFAULT_MAX_TOKENS)
    states={}
    messages={}
    marker=None
    def handler(req):
        nonlocal marker
        body=json.loads(req.content) if req.content else {}
        path=req.url.path
        if req.method=="PATCH":
            states[path.split("/")[-1]]=body["context_window"]
            return response(body)
        if path.endswith("/messages"):
            sid=path.split("/")[-2]
            if req.method=="POST":
                messages.setdefault(sid,[]).append(body)
                return response(body)
            return response({"messages":messages.get(sid,[])})
        if req.method=="GET" and "/sessions/" in path:
            return response({"context_window":states[path.split("/")[-1]]})
        if path.endswith("/chat"):
            prompt=body["messages"][0]["content"]
            if "FIX-" in prompt:marker=re.search(r"FIX-[A-F0-9]{20}",prompt).group()
            if prompt.startswith("a "):
                return frames([{"type":"error","code":"CONTEXT_LIMIT","retryable":False},{"type":"done","success":False,"completed":False}])
            if prompt.startswith("What was"):
                return done(marker,[{"type":"context_compressing","threshold_tokens":budget.token_limit,"context_window":budget.effective_window}])
            return done(marker)
        return base(req,body)
    r=adv.run_case(case,"http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler))
    assert r["outcome"]=="probe_pass",r
    assert r["evidence"]["input_estimated_tokens"]>budget.token_limit and r["full_agent_success"] is None
    if case=="ST04":assert r["evidence"]["observed_rounds"]==2

def test_token_text_uses_real_estimator():
    from src.agent.context_guard import estimate_context_tokens
    text,actual=adv.token_text(3000)
    assert actual==estimate_context_tokens([{"role":"user","content":text}])>=3000


def test_hardware_profile_read_write(outside):
    stored={}
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        path=req.url.path
        if path.endswith("/hardware-profiles") and req.method=="POST":
            stored.update(body,id="hp-fixture")
            return response(dict(stored))
        if path.endswith("/hardware-profiles/hp-fixture"):
            return response(dict(stored))
        if path.endswith("/chat"):
            prompt=body["messages"][0]["content"]
            if prompt.startswith("Search hardware"):
                ev=call("hardware_profile",{"action":"search"},{"profiles":[{"id":stored["id"]}]},"a")
                ev+=call("hardware_profile",{"action":"get","id":stored["id"]},{"profile":dict(stored)},"b")
                return done(stored["pins"]["GPIO4"],ev)
            stored["clock"]=re.search(r"FIX-[0-9A-F]{20}",prompt).group()
            return done("saved",call("hardware_profile",{"action":"upsert"},{"profile":dict(stored)}))
        return base(req,body)
    r=adv.run_case("W01","http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler))
    assert r["outcome"]=="pass",r
    assert r["full_agent_success"] is None
    assert r["evidence"]["hardware_profile"]["before"]["pins"]==stored["pins"]

def test_tool_accumulation(outside):
    states={}
    def handler(req):
        body=json.loads(req.content) if req.content else {}
        path=req.url.path
        if req.method=="PATCH":
            states[path.split("/")[-1]]=body["context_window"]
            return response(body)
        if req.method=="GET" and "/sessions/" in path:
            return response({"context_window":states[path.split("/")[-1]]})
        if path.endswith("/chat"):
            root=Path(body["workspace_root"])
            prompt=body["messages"][0]["content"]
            if prompt.startswith("Read every"):
                files=sorted(root.glob("part-*.txt"))
                events=[]
                for i,p in enumerate(files):
                    events+=call("read_file",{"path":p.name},{"output":p.read_text(encoding="utf-8")},str(i))
                return frames(events+[{"type":"error","code":"CONTEXT_LIMIT","retryable":False},{"type":"done","success":False,"completed":False}])
            text=(root/"part-00.txt").read_text(encoding="utf-8")
            return done(text.splitlines()[0],call("read_file",{"path":"part-00.txt"},{"output":text}))
        return base(req,body)
    r=adv.run_case("ST03","http://127.0.0.1:58081",outside,"Text",42,transport=httpx.MockTransport(handler))
    assert r["outcome"]=="probe_pass",r
    assert r["evidence"]["observed_output_tokens"]>=r["evidence"]["limit"]
