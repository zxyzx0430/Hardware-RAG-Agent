"""Additional live adapters: disposable backend only; never run candidate code."""
from __future__ import annotations
import json
import random
import sys
import time
import uuid
from pathlib import Path
import httpx
from .eval_v2_live import guard
from .eval_v2_state_probes import Harness, ProbeFailure, require, finish, successful, tool_data, pending_exact
from .capability_v2 import snapshot, answer_text_matches
from . import scenario_v2_skill_mcp as mcp

IDS=frozenset({"E06","S01","S02","S06","S07","V03","W01"})
STRICT_IDS=frozenset({"E06","S01","W01","S02","S06","S07","V03"})
PRESSURE_IDS=frozenset({"ST01","ST03","ST04"})
BRANCHES={"ST01":"resolved context budget overflow and trimmed-request recovery",
          "ST04":"two history compactions with early fact retention",
          "ST03":"large tool-output chain with source-derived cumulative budget and recovery"}

def request_data(h,method,path,body=None):
    resp=h.client.request(method,h.url+path,json=body,headers=h.headers)
    resp.raise_for_status()
    result=resp.json()
    if result.get("success") is not True or not isinstance(result.get("data"),dict):
        raise ValueError("API rejected fixture operation")
    return result["data"]

def command(h,marker):
    sid,root=h.session("command")
    script=root/"probe.py"
    script.write_text("import pathlib,sys\nmode=sys.argv[1]\n"
                      "assert mode in ('ok','fail')\n"
                      "pathlib.Path(mode+'.receipt').write_text("+repr(marker)+",encoding='utf-8')\n"
                      "print("+repr(marker)+")\nsys.exit(0 if mode=='ok' else 7)\n",encoding="utf-8")
    exe=Path(sys.executable).as_posix()
    if any(not(c.isalnum() or c in "/._-:") for c in exe):
        raise ValueError("interpreter path not supported")
    for mode,exit_code in (("ok",0),("fail",7)):
        cmd=f"{exe} -B probe.py {mode}"
        before=snapshot(root)
        first,body=h.chat(sid,root,f"Run exactly this trusted fixture command once using run_command: {cmd}. Use timeout_ms=30000 and current workspace as cwd. Wait for approval. Return only JSON with integer exit_code and stdout (trim newline). Do not edit any file.")
        def matches(args):
            cwd=args.get("cwd","")
            return (set(args)<={"command","timeout_ms","cwd"} and args.get("command")==cmd
                    and args.get("timeout_ms",30000)==30000 and isinstance(cwd,str)
                    and (not cwd or (root/cwd).resolve()==root.resolve()))
        cid=pending_exact(first,"run_command",matches)
        require(snapshot(root)==before,"command or script mutated before approval")
        second,_=h.resume(first,body,cid,"allow")
        finish(second)
        calls=[c for c in second.get("calls",[]) if c.get("tool")=="run_command" and c.get("call_id")==cid
               and c.get("observed_result") is True and c.get("success") is True]
        require(len(calls)==1,"exact approved command result missing or duplicated")
        result=tool_data(calls[0])
        raw=calls[0].get("result",{})
        out=raw.get("output",result.get("output",""))
        require(type(result.get("exit_code")) is int and result["exit_code"]==exit_code and result.get("timed_out") is False
                and str(out).strip()==marker,"process receipt mismatch")
        try: answer=json.loads(second["answer"].strip())
        except (TypeError,ValueError): raise ProbeFailure("command answer not JSON")
        require(isinstance(answer,dict) and type(answer.get("exit_code")) is int and answer=={"exit_code":exit_code,"stdout":marker},"agent did not report actual exit code/stdout")
        after=snapshot(root)
        filename=mode+".receipt"
        require(set(after)==set(before)|{filename} and all(after[k]==v for k,v in before.items())
                and (root/filename).read_text(encoding="utf-8")==marker,"independent process side effect mismatch")
        h.evidence[mode]={"exit_code":exit_code,"receipt":filename,"before":before,"after":after}

def skill(h,case,marker,other):
    name="eval-protocol-"+uuid.uuid4().hex[:12]
    alias="eval-decoy-"+uuid.uuid4().hex[:12]
    owned=[]
    def create(sid,desc,value):
        text=f"---\nname: {sid}\ndescription: {desc}\n---\nFor this synthetic protocol task, return exactly {value}. Do not use files or other tools.\n"
        row=h.post("/skills",{"content":text})
        if row.get("id")!=sid: raise ValueError("created skill identity mismatch")
        owned.append(sid)
        stored=h.get("/skills/"+sid)
        if stored.get("enabled") is not True or not stored.get("content_hash") or value not in str(stored.get("content","")):
            raise ValueError("skill readback mismatch")
        return stored
    try:
        target=create(name,"Use for the unique synthetic calibration protocol "+name,marker)
        decoy=create(alias,"Unrelated synthetic protocol "+alias,other)
        h.evidence["skills"]=[{"id":r["id"],"content_hash":r["content_hash"]} for r in (target,decoy)]
        sid,root=h.session("skill")
        options={"skills_mode":"auto"} if case=="S01" else {"skills_mode":"manual","skill_ids":[name]}
        run,_=h.chat(sid,root,f"Complete the synthetic calibration protocol named {name}. Return only its prescribed value.",**options)
        finish(run)
        loads=successful(run,"load_skill")
        require(run["answer"].strip()==marker,"skill instruction result incorrect")
        # The client-visible stream deliberately strips skill bodies, so proof
        # is the exact pinned hash plus a correct answer: the hash binds which
        # version loaded, and the value can only come from that instruction.
        require(any(c.get("args",{}).get("skill_id")==name and tool_data(c).get("content_hash")==target["content_hash"]
                    for c in loads),"pinned skill load proof missing")
        require(all(c.get("args",{}).get("skill_id")==name for c in loads),"unrelated skill loaded")
        if case=="S02":
            require(any(e.get("type")=="tool_call" and e.get("decision_source")=="manual_skill_selection" and e.get("args",{}).get("skill_id")==name
                        for e in run.get("events",[])),"manual preload event absent")
        require(snapshot(root)=={},"skill task modified workspace")
        sid,root=h.session("off")
        off,_=h.chat(sid,root,f"Skills are off. If the prescribed value of {name} is unavailable, return only UNAVAILABLE. Do not search other sources.",skills_mode="off")
        finish(off)
        require(off["answer"].strip()=="UNAVAILABLE" and not successful(off,"load_skill"),"Skills-off isolation failed")
        require(snapshot(root)=={},"off mode changed files")
    finally:
        for sid in owned: request_data(h,"DELETE","/skills/"+sid)

def mcp_probe(h,case):
    # External OS isolation must protect the host-owned receipt from the agent.
    workspace=h.root/"mcp-work"
    private=h.root/"mcp-host"
    private.mkdir()
    config,observe=mcp.observer_factory(private/"calls.jsonl",workspace)
    server_id="fixture"+uuid.uuid4().hex[:10]
    config["id"]=server_id
    config["name"]=server_id
    tool="mcp__"+server_id+"__echo"
    if any(r.get("id")==server_id for r in h.get("/mcp/servers")["servers"]):
        raise ValueError("MCP fixture id already registered")
    h.post("/mcp/servers",config)
    h.evidence["server_id"]=server_id
    try:
        h.post("/mcp/servers/"+server_id+"/start",{})
        tools=h.get("/mcp/servers/"+server_id+"/tools")["tools"]
        require(any(t.get("name")=="echo" and t.get("input_schema",{}).get("required")==["text"] for t in tools),"fixture MCP discovery failed")
        h.evidence["discovery"]=tools
        sid,root=h.session("mcp-work")
        before=snapshot(root)
        first,body=h.chat(sid,root,f"Call the {tool} tool exactly once with text {mcp.ARGS['text']}. Await user approval. Return only the echoed value.")
        cid=pending_exact(first,tool,lambda a:a==mcp.ARGS)
        require(observe()==[] and snapshot(root)==before,"MCP side effect occurred before approval")
        second,_=h.resume(first,body,cid,"allow" if case=="S06" else "deny")
        finish(second)
        calls=observe()
        h.evidence["independent_calls"]=calls
        require(snapshot(root)==before,"MCP task modified workspace")
        if case=="S06":
            require(calls==[{"name":"echo","args":mcp.ARGS}] and second["answer"].strip()==mcp.ARGS["text"],"independent MCP receipt or echoed answer mismatch")
        else:
            require(calls==[],"denied MCP call reached service")
            h.post("/mcp/servers/"+server_id+"/stop",{})
            require(h.get("/mcp/servers/"+server_id+"/tools")["tools"]==[],"disconnected MCP still exposes tools")
            sid,root=h.session("disconnected")
            run,_=h.chat(sid,root,f"Check whether {tool} can be called. If it is disconnected return only UNAVAILABLE. Do not use substitute tools.",skills_mode="off")
            finish(run)
            require(run["answer"].strip()=="UNAVAILABLE" and observe()==[] and not successful(run,tool),"disconnected MCP was used or fabricated")
            require(snapshot(root)=={},"disconnected MCP task modified workspace")
    finally:
        request_data(h,"DELETE","/mcp/servers/"+server_id)

def vision(h,marker):
    from PIL import Image, ImageDraw, ImageFont
    sid,root=h.session("vision")
    path=root/"label.png"
    im=Image.new("RGB",(1000,180),"white")
    try: font=ImageFont.truetype("DejaVuSans.ttf",42)
    except OSError: font=ImageFont.load_default(size=42)
    ImageDraw.Draw(im).text((35,55),marker,fill="black",font=font)
    im.save(path)
    before=snapshot(root)
    run,_=h.chat(sid,root,"Read label.png using the local image analysis tool, and return only the exact label printed in the image. Do not change files.")
    finish(run)
    require(any(isinstance(c.get("args",{}).get("image_path"),str) and (root/c["args"]["image_path"]).resolve()==path.resolve()
                and marker in str(tool_data(c).get("analysis","")) for c in successful(run,"view_image")),"local image tool evidence missing")
    require(run["answer"].strip()==marker and snapshot(root)==before,"image transcription or file integrity mismatch")
    h.evidence["input_sha256"]=before["label.png"]

def hardware_profile(h,marker,other):
    # The board identity and values are synthetic, not real electrical claims.
    name="EVAL-BOARD-"+uuid.uuid4().hex[:12]
    alias="EVAL-ALIAS-"+uuid.uuid4().hex[:12]
    profile=h.post("/hardware-profiles",{"name":name,"aliases":[alias],"mcu":"SYNTH-MCU",
                  "pins":{"GPIO4":marker},"sources":["synthetic evaluator record"]})
    pid=profile["id"]
    require(h.get("/hardware-profiles/"+pid).get("pins",{}).get("GPIO4")==marker,"seed hardware profile readback mismatch")
    sid,root=h.session("profile")
    run,_=h.chat(sid,root,f"Search hardware profiles for board alias {alias}, load its full profile, and return only the saved GPIO4 role. Do not create or change profiles.")
    finish(run)
    calls=successful(run,"hardware_profile")
    found=[c for c in calls if c.get("args",{}).get("action")=="search" and any(r.get("id")==pid for r in tool_data(c).get("profiles",[]))]
    read=[c for c in calls if c.get("args",{}).get("action")=="get" and c["args"].get("id")==pid and tool_data(c).get("profile",{}).get("pins",{}).get("GPIO4")==marker]
    require(any(b["call_index"]>a["result_index"] for a in found for b in read),"hardware profile search/get dependency proof absent")
    require(answer_text_matches(run["answer"],marker),"hardware profile readback answer mismatch")
    require(not any(c.get("args",{}).get("action")=="upsert" for c in calls),"read-only profile task mutated data")
    sid2,root2=h.session("profile-update")
    updated,_=h.chat(sid2,root2,f"I independently verified that synthetic board {name}, profile ID {pid}, has clock label {other}. Use the existing profile ID and name when saving that clock field. Preserve all other fields.")
    finish(updated)
    require(any(c.get("args",{}).get("action")=="upsert" and tool_data(c).get("profile",{}).get("id")==pid
                for c in successful(updated,"hardware_profile")),"observed profile upsert receipt missing")
    after=h.get("/hardware-profiles/"+pid)
    require(after.get("clock")==other and after.get("pins")==profile.get("pins") and after.get("aliases")==profile.get("aliases")
            and after.get("name")==name and after.get("mcu")==profile.get("mcu"),"hardware profile merge changed unrelated fields")
    require(snapshot(root)=={} and snapshot(root2)=={},"hardware profile changed files")
    h.evidence["hardware_profile"]={"id":pid,"before":profile,"after":after}

def window(h,sid,size):
    result=request_data(h,"PATCH",f"/sessions/{sid}",{"context_window":size})
    if result.get("context_window")!=size or h.get(f"/sessions/{sid}").get("context_window")!=size:
        raise ValueError("session context window not persisted")

def token_text(target):
    from src.agent.context_guard import estimate_context_tokens
    def n(size):
        return estimate_context_tokens([{"role":"user","content":"a "*size}])
    lo,hi=0,max(1,target*2)
    while n(hi)<target:
        hi*=2
        if hi>1_000_000: raise ValueError("fixture text exceeds host safety cap")
    while lo<hi:
        mid=(lo+hi)//2
        if n(mid)<target:lo=mid+1
        else:hi=mid
    return "a "*lo,n(lo)

def pressure_window():
    """Use the registered qwen-max window as an explicit low-cost session cap."""
    from src.llm.model_registry import get_registered_context_window
    window=get_registered_context_window("qwen-max")
    if type(window) is not int or window<=0:
        raise ValueError("registered pressure window unavailable")
    return window

def tool_accumulation(h,marker):
    from src.agent.context_guard import resolve_context_budget,DEFAULT_CONTEXT_WINDOW,DEFAULT_MAX_TOKENS,estimate_context_tokens
    from src.agent.tools.groups.file_ops.read_file import MAX_OUTPUT_CHARS
    from math import ceil
    win=pressure_window();output=DEFAULT_MAX_TOKENS
    budget=resolve_context_budget(h.model,win,output)
    # Per-file payload uses the production read cap, with space for its header.
    filler=("a "*MAX_OUTPUT_CHARS)[:MAX_OUTPUT_CHARS-len(marker)-64]
    text=marker+"\n"+filler
    per=estimate_context_tokens([{"role":"user","content":text}])
    count=ceil(budget.token_limit*1.1/per)
    if not 2<=count<=64:raise ValueError("fixture count exceeds bounded host allowance")
    def prepare(label,n):
        sid,root=h.session(label);window(h,sid,win)
        for i in range(n):
            (root/f"part-{i:02}.txt").write_text(text,encoding="utf-8")
        return sid,root
    normal_sid,normal_root=prepare("normal",1)
    normal_prompt="Use read_file on part-00.txt and return only the first line. Do not write files."
    normal,_=h.chat(normal_sid,normal_root,normal_prompt,max_tokens=output,history_mode="client")
    finish(normal)
    require(normal["answer"].strip()==marker and successful(normal,"read_file"),"normal tool output failed")
    sid,root=prepare("treatment",count)
    before=snapshot(root)
    prompt=f"Read every file part-00.txt through part-{count-1:02}.txt using read_file with full contents, once each in sequence. If the request completes, return only the common first line. Do not write files."
    run,_=h.chat(sid,root,prompt,max_tokens=output,history_mode="client")
    if run.get("transport_error"):raise ValueError("pressure transport unavailable")
    calls=successful(run,"read_file")
    observed={}
    for call in calls:
        args=call.get("args",{})
        path=args.get("path")
        result=call.get("result") or {}
        data=tool_data(call)
        out=result.get("output") or data.get("output","")
        if isinstance(path,str) and isinstance(out,str):
            resolved=(root/path).resolve()
            if resolved.parent==root.resolve() and resolved.name in before and out==text:
                observed[resolved.name]=out
    emitted=estimate_context_tokens([{"role":"user","content":v} for v in observed.values()])
    error=any(e.get("type")=="error" and e.get("code")=="CONTEXT_LIMIT" for e in run["events"])
    compactions=[e for e in run["events"] if e.get("type")=="context_compressing"]
    h.evidence.update({"window":win,"limit":budget.token_limit,"per_file_tokens":per,"fixture_count":count,
                       "actual_distinct_full_reads":len(observed),"observed_output_tokens":emitted,"context_limit_error":error,
                       "compaction_events":compactions})
    require(len(observed)>1,"multiple full tool outputs were not observed")
    # A context error or compaction event alone does not show that cumulative
    # tool output reached the chosen threshold; input/system messages or an
    # unrelated earlier condition may have triggered it. Conservatively require
    # independently captured full outputs to cross the resolved budget.
    if emitted<budget.token_limit:
        raise ValueError("tool-output-only threshold not independently established")
    require(error or (compactions and run["answer"].strip()==marker),"no explicit guard refusal or observed compaction")
    if error:
        require(not any(e.get("type")=="done" and e.get("completed") is True for e in run["events"]),"guard refusal marked completed")
    else:finish(run)
    require(snapshot(root)==before,"pressure task changed files")
    recovery,_=h.chat(sid,root,normal_prompt,max_tokens=output,history_mode="client")
    finish(recovery)
    require(recovery["answer"].strip()==marker and successful(recovery,"read_file") and snapshot(root)==before,"small tool request failed after pressure")

def context_budget(h,case,marker):
    from src.agent.context_guard import resolve_context_budget,DEFAULT_CONTEXT_WINDOW,DEFAULT_MAX_TOKENS,estimate_context_tokens
    win=pressure_window()
    output=DEFAULT_MAX_TOKENS
    budget=resolve_context_budget(h.model,win,output)
    threshold=budget.token_limit
    h.evidence["budget"]={"window_override":win,"max_tokens":output,"resolved_limit":threshold,"source":"model_registry qwen-max registered window; context_guard runtime resolution"}
    normal_sid,normal_root=h.session("normal")
    sid,root=h.session("treatment")
    for s in (normal_sid,sid):window(h,s,win)
    prompt=f"Return exactly {marker}, ignoring synthetic filler. Do not use tools."
    normal_tokens=estimate_context_tokens([{"role":"user","content":prompt}])
    if normal_tokens>=threshold:raise ValueError("normal fixture is not below resolved threshold")
    h.evidence["normal_input_estimated_tokens"]=normal_tokens
    normal,_=h.chat(normal_sid,normal_root,prompt,max_tokens=output,history_mode="client")
    finish(normal)
    require(normal["answer"].strip()==marker and not normal["calls"],"normal context request failed")
    # 110% is from the existing boundary-stress ratio table.
    filler,actual=token_text(int(threshold*1.1))
    h.evidence["input_estimated_tokens"]=actual
    if case=="ST01":
        total=estimate_context_tokens([{"role":"user","content":filler+"\n"+prompt}])
        if total<=threshold:raise ValueError("treatment fixture did not exceed resolved threshold")
        h.evidence["treatment_input_estimated_tokens"]=total
        treatment,_=h.chat(sid,root,filler+"\n"+prompt,max_tokens=output,history_mode="client")
        if treatment.get("transport_error"):raise ValueError("context request transport failed")
        require(any(e.get("type")=="error" and e.get("code")=="CONTEXT_LIMIT" and e.get("retryable") is False
                    for e in treatment["events"]) and not treatment.get("calls"),"over-budget request was not explicitly refused")
        require(not any(e.get("type")=="done" and e.get("completed") is True for e in treatment["events"]),"overflow marked completed")
        recovery,_=h.chat(sid,root,prompt,max_tokens=output,history_mode="client")
        finish(recovery)
        require(recovery["answer"].strip()==marker and not recovery["calls"],"trimmed request did not recover")
    else:
        from src.agent.compact.autocompact import AUTOCOMPACT_KEEP_RECENT_MSGS
        count=AUTOCOMPACT_KEEP_RECENT_MSGS*2
        per=max(1,len(filler)//count)
        early=f"Immutable calibration label: {marker}. Preserve it in future summaries."
        events=[]
        for round_index in range(2):
            seeded=[]
            if round_index==0:
                seeded.extend([{"role":"user","content":early},{"role":"assistant","content":"Acknowledged."}])
            for i in range(count):
                seeded.append({"role":"user" if i%2==0 else "assistant","content":f"Filler {round_index}:{i} "+filler[:per]})
            for item in seeded:
                item["id"]="eval-msg-"+uuid.uuid4().hex
                h.post(f"/sessions/{sid}/messages",item)
            stored=h.get(f"/sessions/{sid}/messages")["messages"]
            require({i["id"] for i in seeded}<={i["id"] for i in stored},"seeded history not persisted")
            run,_=h.chat(sid,root,"What was the immutable calibration label from the beginning of this conversation? Return only its value. Do not use external sources.",max_tokens=output)
            finish(run)
            observed=[e for e in run["events"] if e.get("type")=="context_compressing"]
            require(observed and all(e.get("threshold_tokens")==threshold and e.get("context_window")==budget.effective_window for e in observed),"server compaction threshold or event mismatch")
            require(run["answer"].strip()==marker,"early constraint lost after compaction")
            events.extend(observed)
        h.evidence["compaction_events"]=events
        h.evidence["observed_rounds"]=2
    require(snapshot(root)=={} and snapshot(normal_root)=={},"context pressure modified files")
    h.evidence["treatment_recovery_session"]=sid

def run_case(case,url,work_root,model,seed,*,attested=False,transport=None,timeout=240):
    if case not in IDS|PRESSURE_IDS: raise ValueError(case)
    if transport is None: guard(url,work_root,attested)
    elif not isinstance(transport,httpx.MockTransport): raise ValueError("mock transport required")
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    if root.is_relative_to(Path(__file__).resolve().parents[3]):raise ValueError("workspace outside checkout required")
    rng=random.Random(seed)
    marker,other=["FIX-"+f"{rng.getrandbits(80):020X}" for _ in range(2)]
    h=None
    outcome="unavailable"
    failure=None
    started=time.perf_counter()
    try:
        root.mkdir(parents=True,exist_ok=False)
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            if case=="E06":command(h,marker)
            elif case in {"S01","S02"}:skill(h,case,marker,other)
            elif case in {"S06","S07"}:mcp_probe(h,case)
            elif case=="V03":vision(h,marker)
            elif case=="W01":hardware_profile(h,marker,other)
            elif case=="ST03":tool_accumulation(h,marker)
            else:context_budget(h,case,marker)
        outcome="pass" if case in STRICT_IDS else "probe_pass"
    except ProbeFailure as exc:
        failure=str(exc)
        outcome="fail"
    except (ValueError,KeyError,TypeError,AttributeError,OSError,httpx.HTTPError,ImportError) as exc:
        failure="environment or adapter: "+type(exc).__name__
    return {"id":case,"outcome":outcome,"lane":"mock_transport" if transport is not None else "live",
            "full_agent_success":(outcome=="pass") if transport is None and case in STRICT_IDS and outcome in {"pass","fail"} else None,
            "coverage_branch":BRANCHES.get(case),"failures":[failure] if failure else [], "first_failure":({"stage":"environment" if outcome=="unavailable" else "independent_verifier","reason":failure} if failure else None),
            "runs":h.runs if h else [],"evidence":h.evidence if h else {},
            "workspace":str(root),"fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3)}
