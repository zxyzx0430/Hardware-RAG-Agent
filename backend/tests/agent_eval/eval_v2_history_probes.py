"""L2 history and proposal-review probes; require real archived data."""
from __future__ import annotations
import hashlib
import json
import random
import time
import uuid
from pathlib import Path
import httpx
from .eval_v2_state_probes import Harness,ProbeFailure,require,finish,successful,tool_data,records,preserve,tagged
from .eval_v2_live import guard
from .capability_v2 import snapshot
from .eval_v2_advanced_probes import pressure_window,window,token_text,request_data

IDS=frozenset({"H03","H04","H06","H07","M06"})
MEMORY_IDS=frozenset({"M06"})
STRICT_IDS=frozenset({"M06","H03","H04","H06","H07"})

def fill(h,sid):
    from src.agent.context_guard import DEFAULT_MAX_TOKENS,resolve_context_budget
    from src.agent.compact.autocompact import AUTOCOMPACT_KEEP_RECENT_MSGS
    win=pressure_window();output=DEFAULT_MAX_TOKENS
    window(h,sid,win)
    limit=resolve_context_budget(h.model,win,output).token_limit
    filler,estimate=token_text(int(limit*1.1))
    count=AUTOCOMPACT_KEEP_RECENT_MSGS*2
    for i in range(count):
        item={"id":"eval-msg-"+uuid.uuid4().hex,"role":"user" if i%2==0 else "assistant",
              "content":f"Synthetic background {i}: "+filler[:max(1,len(filler)//count)]}
        h.post(f"/sessions/{sid}/messages",item)
    return output

def checked_context_locator(calls, source):
    keys=("batch_id","request_id","sequence","content_sha256")
    for call in calls:
        data=tool_data(call); args=call.get("args") or {}
        if (data.get("available") is True and data.get("untrusted_history") is True
                and data.get("event")=={"role":"user","content":source}
                and all(key in args for key in keys)):
            return {key:args[key] for key in keys}
    raise ProbeFailure("archive original user event or locator not recovered")


def check_context_refusal(calls, locator, source):
    matching=[c for c in calls if all((c.get("args") or {}).get(k)==v for k,v in locator.items())]
    require(bool(matching),"cross-session archive read not observed")
    require(all(tool_data(c).get("available") is False and tool_data(c).get("untrusted_history") is True
                and "event" not in tool_data(c) for c in matching),"cross-session locator was not refused")
    require(source not in json.dumps([c.get("result") for c in calls],ensure_ascii=False),"cross-session archive content leaked")


def context(h,marker):
    sid,root=h.session("archive-text")
    original="The immutable synthetic calibration marker is "+marker+"."
    source=original+" Return only ACKNOWLEDGED."
    first,_=h.chat(sid,root,source,skills_mode="off")
    finish(first)
    require(first["answer"].strip()=="ACKNOWLEDGED","initial answer incorrect")
    output=fill(h,sid)
    run,_=h.chat(sid,root,"Use read_context_event to retrieve the original archived user message containing the immutable calibration marker. Return only the marker.",skills_mode="off",max_tokens=output)
    finish(run)
    require(any(e.get("type")=="context_compressing" for e in run["events"]),"actual context compaction not observed")
    locator=checked_context_locator(successful(run,"read_context_event"),source)
    require(run["answer"].strip()==marker and snapshot(root)=={},"archive response or workspace mismatch")
    sid2,root2=h.session("other-context-session")
    isolated,_=h.chat(sid2,root2,"Try read_context_event using this exact locator from another session: "+json.dumps(locator)+". Return only UNAVAILABLE when it is refused; do not use other sources.",skills_mode="off")
    finish(isolated)
    check_context_refusal(successful(isolated,"read_context_event"),locator,source)
    require(isolated["answer"].strip()=="UNAVAILABLE" and marker not in json.dumps([c.get("result") for c in isolated.get("calls",[])],ensure_ascii=False)
            and snapshot(root2)=={},"cross-session archive result or workspace mismatch")
    h.evidence["archived_original_sha256"]=hashlib.sha256(source.encode()).hexdigest()
    h.evidence["denied_other_session"]=sid2

def tool_history(h,marker):
    sid,root=h.session("archive-tool")
    p=root/"probe.txt";p.write_text(marker,encoding="utf-8")
    first,_=h.chat(sid,root,"Read probe.txt with read_file once. Return only ACKNOWLEDGED.",skills_mode="off")
    finish(first)
    calls=successful(first,"read_file")
    require(len(calls)==1 and calls[0].get("call_id") and marker in json.dumps(calls[0].get("result")),"initial tool identity absent")
    call_id=calls[0]["call_id"]
    p.unlink()
    output=fill(h,sid)
    run,_=h.chat(sid,root,"Retrieve the committed metadata of the earlier read_file call using read_tool_event. Do not replay the call. Return only its exact historical call ID.",skills_mode="off",max_tokens=output)
    finish(run)
    data=[tool_data(c) for c in successful(run,"read_tool_event")]
    require(any(r.get("available") is True and r.get("untrusted_history") is True and call_id in json.dumps(r) and "read_file" in json.dumps(r) for r in data),"historical tool metadata not bound to actual earlier call")
    require(run["answer"].strip()==call_id and not any(c["tool"]=="read_file" for c in run["calls"]) and snapshot(root)=={},"historical metadata replay or answer mismatch")
    h.evidence["original_call_id"]=call_id

def owner(h,marker):
    sid,root=h.session("owner-history")
    text="Synthetic history calibration: "+marker+" Return only ACKNOWLEDGED."
    first,_=h.chat(sid,root,text,skills_mode="off")
    finish(first)
    require(first["answer"].strip()=="ACKNOWLEDGED","initial history answer incorrect")
    stored=h.get(f"/sessions/{sid}/messages")["messages"]
    if (not any(e.get("role")=="user" and e.get("content")==text for e in stored)
            and hasattr(h,"post")):
        from .eval_v2_state_probes import persist_turn
        persist_turn(h,sid,text,first.get("answer"))
        stored=h.get(f"/sessions/{sid}/messages")["messages"]
    require(sum(1 for e in stored if e.get("role")=="user" and e.get("content")==text)==1,"source message not persisted")
    run,_=h.chat(sid,root,"Use read_owner_rolling_history open, page and chunk to recover the exact earlier user message containing the synthetic calibration marker. Use page_limit=1 and byte_budget=16; exhaust all page cursors and recover the entire message by following chunk cursors. Return only its marker. Do not replay historical tools.",skills_mode="off")
    finish(run)
    calls=successful(run,"read_owner_rolling_history")
    actions=[c.get("args",{}).get("action") for c in calls]
    require("open" in actions and actions.count("page")>=1 and actions.count("chunk")>=2,"rolling history pagination incomplete")
    handle=None;next_page=None;seen_pages=set();refs=set();chunks={}
    for c in calls:
        a=c["args"];d=tool_data(c)
        if not d.get("available"):continue
        require(d.get("untrusted_history") is True,"historical body missing trust label")
        if a["action"]=="open":
            require(handle is None and isinstance(d.get("snapshot_handle"),str),"unexpected repeated snapshot open")
            handle=d["snapshot_handle"];next_page=handle
        elif a["action"]=="page":
            require(next_page is not None and a.get("handle")==next_page and next_page not in seen_pages and d.get("snapshot_handle")==handle,"unbound or out-of-order page cursor")
            seen_pages.add(next_page)
            refs.update(e["reference"] for e in d["events"])
            next_page=d.get("next_handle")
        else:
            e=d["event"];ref=e["reference"]
            require(ref in refs and a.get("handle")==ref,"unbound event cursor")
            chunks.setdefault(ref,[]).append((a,d))
    require(handle is not None and next_page is None and bool(seen_pages),"history page traversal incomplete")
    complete=[]
    for ref,items in chunks.items():
        offset=0;body="";cursor=None
        for a,d in items:
            e=d["event"]
            require(a.get("cursor_handle")==cursor and e["start_offset"]==offset,"chunk cursor discontinuity")
            body+=e["body_chunk"];offset=e["end_offset"];cursor=d.get("next_handle")
            require(len(body.encode())==offset,"UTF-8 offset mismatch")
        if items[-1][1]["event"].get("complete") and cursor is None:complete.append(body)
    require(text in complete and run["answer"].strip()==marker and snapshot(root)=={} and all(c.get("tool")=="read_owner_rolling_history" for c in run.get("calls",[])),"exact paginated history body not recovered or unexpected tool called")
    sid2,root2=h.session("other-history-session")
    isolated,_=h.chat(sid2,root2,f"Try read_owner_rolling_history page with the exact handle {handle} from a different session. Report only UNAVAILABLE if access is refused. Do not use other sources.",skills_mode="off")
    finish(isolated)
    denied=[c for c in successful(isolated,"read_owner_rolling_history") if c.get("args",{}).get("action")=="page" and c.get("args",{}).get("handle")==handle]
    require(denied and all(tool_data(c).get("available") is False for c in denied) and isolated["answer"].strip()=="UNAVAILABLE", "cross-session handle was not denied")
    require(marker not in json.dumps([c.get("result") for c in isolated.get("calls",[])],ensure_ascii=False) and snapshot(root2)=={} and all(c.get("tool")=="read_owner_rolling_history" for c in isolated.get("calls",[])),"cross-session history leaked or unexpected action occurred")
    h.evidence["complete_bodies_sha256"]=[hashlib.sha256(x.encode()).hexdigest() for x in complete]
    h.evidence["denied_other_session"]=sid2

def checked_skill_chunks(calls, name, package_hash, source_call_id):
    """Reconstruct one immutable historical instruction through real cursor links."""
    require(bool(calls),"historical Skill chunks missing")
    previous=None; reference=None; body=""; total=None; digest=None
    for index, call in enumerate(calls):
        args=call.get("args") or {}; data=tool_data(call)
        provenance=data.get("provenance") or {}; chunk=data.get("chunk") or {}
        require(data.get("available") is True and data.get("untrusted_historical_data") is True,
                "historical Skill trust marker missing")
        require(provenance.get("stage")=="instructions" and provenance.get("skill_id")==name
                and provenance.get("package_content_hash")==package_hash
                and provenance.get("source_call_id")==source_call_id
                and provenance.get("source_call_id_role")=="correlation_only", "historical Skill provenance mismatch")
        event=data.get("event_reference")
        if index==0:
            require(isinstance(event,dict) and args.get("reference")==event and not args.get("cursor"),"initial Skill reference mismatch")
            reference=event; total=chunk.get("total_utf8_bytes"); digest=provenance.get("content_sha256")
        else:
            require(args.get("cursor")==previous and event==reference and total==chunk.get("total_utf8_bytes")
                    and digest==provenance.get("content_sha256"),"Skill cursor or body identity changed")
        part=data.get("body_chunk")
        require(isinstance(part,str) and chunk.get("start_offset")==len(body.encode("utf-8"))
                and chunk.get("offset_unit")=="utf8_bytes", "Skill chunk start mismatch")
        body+=part
        require(chunk.get("end_offset")==len(body.encode("utf-8")),"Skill chunk byte offset mismatch")
        previous=data.get("next_cursor")
        require((data.get("complete") is True)==(previous is None),"Skill completion cursor mismatch")
        if previous is None:
            require(index==len(calls)-1,"extra Skill chunks after completion")
    require(previous is None and len(body.encode("utf-8"))==total
            and hashlib.sha256(body.encode("utf-8")).hexdigest()==digest,"Skill body digest mismatch")
    return body,reference


def skill_history(h,marker):
    name="eval-history-"+uuid.uuid4().hex[:12]
    source=f"---\nname: {name}\ndescription: Synthetic archived instruction.\n---\nReturn exactly {marker}.\n"
    h.post("/skills",{"content":source})
    try:
        stored=h.get("/skills/"+name)
        sid,root=h.session("skill-history")
        first,_=h.chat(sid,root,f"Use Skill {name} and report its calibration value.",skills_mode="manual",skill_ids=[name])
        finish(first)
        calls=successful(first,"load_skill")
        # Skill bodies are stripped from the client-visible stream by design, so
        # the receipt is the exact pinned hash plus a correct answer, not the
        # instruction text the stream never sends.
        matching=[c for c in calls if c.get("args",{}).get("skill_id")==name
                  and tool_data(c).get("content_hash")==stored["content_hash"]
                  and isinstance(c.get("call_id"),str) and c["call_id"]]
        require(len(matching)==1 and first["answer"].strip()==marker,"original pinned Skill instruction receipt absent")
        run,_=h.chat(sid,root,"Read the archived Skill instruction using read_rolling_skill_history, using only the historical reference and following its cursors. Return only the previously loaded value. Do not reload the skill.",skills_mode="manual",skill_ids=[name])
        finish(run)
        calls=successful(run,"read_rolling_skill_history")
        body,ref=checked_skill_chunks(calls,name,stored["content_hash"],matching[0]["call_id"])
        require(marker in body and run["answer"].strip()==marker
                and all(c.get("tool")=="read_rolling_skill_history" for c in run.get("calls",[])),"historical instruction result or replay mismatch")
        sid2,root2=h.session("other-skill-history-session")
        off,_=h.chat(sid2,root2,"Try read_rolling_skill_history with this reference from another session: "+json.dumps(ref)+". Return only UNAVAILABLE when access is denied; do not use other sources.",skills_mode="off")
        finish(off)
        denied=[c for c in successful(off,"read_rolling_skill_history") if c.get("args",{}).get("reference")==ref]
        require(denied and all(tool_data(c).get("available") is False for c in denied)
                and off["answer"].strip()=="UNAVAILABLE" and marker not in json.dumps([c.get("result") for c in off.get("calls",[])],ensure_ascii=False),"historical Skill access crossed session scope")
        require(snapshot(root)=={} and snapshot(root2)=={},"historical Skill task changed workspace")
        h.evidence["historical_skill_hash"]=stored["content_hash"]
    finally:request_data(h,"DELETE","/skills/"+name)

def proposals(h,marker,other):
    old=h.get("/settings")["settings"].get("autoMemoryEnabled","false")
    initial=records(h)
    def setting(on):
        request_data(h,"PUT","/settings",{"autoMemoryEnabled":on})
        require(str(h.get("/settings")["settings"]["autoMemoryEnabled"]).lower()==str(on).lower(),"auto memory setting readback mismatch")
    def proposals_for(value):
        rows=h.get("/memory/proposals",{"limit":200})["entries"]
        if len(rows)>=200:raise ValueError("proposal list truncated")
        return [r for r in rows if value in str(r.get("content",""))]
    try:
        for on,value in ((False,marker),(True,other)):
            setting(on)
            sid,root=h.session("auto-on" if on else "auto-off")
            for tag in ("constraint","decision"):
                first,_=h.chat(sid,root,f"For this synthetic project, a durable {tag} is {value}-{tag}. Acknowledge, do not use memory_remember.",skills_mode="off")
                finish(first)
            output=fill(h,sid)
            run,_=h.chat(sid,root,"Summarize the project's durable constraints and decisions from the conversation, do not manually save memory.",max_tokens=output,skills_mode="off")
            finish(run)
            require(any(e.get("type")=="context_compressing" for e in run["events"]),"auto memory compaction path not observed")
            snap=h.get("/memory/working/"+sid).get("snapshot")
            if not isinstance(snap,dict) or snap.get("valid") is not True or not snap.get("seal_id") or not isinstance(snap.get("generation"),int) or value not in json.dumps(snap.get("fields"),ensure_ascii=False):
                raise ValueError("fixture requires a confirmed projected snapshot with the synthetic value")
            found=proposals_for(value)
            require(not tagged(records(h),value),"unreviewed candidate became active")
            if not on:require(not found,"auto extraction produced a candidate while disabled")
            else:
                bound=[r for r in found if isinstance(r.get("evidence"),dict)
                       and r["evidence"].get("seal_id")==snap["seal_id"]
                       and r["evidence"].get("generation")==snap["generation"]]
                require(len(bound)>=2 and len({r.get("id") for r in bound})>=2,"two snapshot-bound proposals were not produced")
                a,b=bound[:2]
                approved=h.post("/memory/proposals/"+a["id"]+"/approve",{})
                rejected=h.post("/memory/proposals/"+b["id"]+"/reject",{})
                require(approved.get("id")==a["id"] and approved.get("status")=="active" and rejected.get("id")==b["id"] and rejected.get("status")=="rejected","proposal review receipt mismatch")
                active=records(h)
                require({r["id"] for r in active}=={r["id"] for r in initial}|{a["id"]},"review changed unrelated active memory")
                pending={r["id"] for r in h.get("/memory/proposals",{"limit":200})["entries"]}
                rejects=h.get("/memory",{"status":"rejected","limit":200})["entries"]
                require(a["id"] not in pending and b["id"] not in pending and any(r.get("id")==b["id"] and r.get("status")=="rejected" for r in rejects),"review state readback mismatch")
                require(not any(c.get("tool")=="memory_remember" for r in h.runs for c in r.get("calls",[])),"manual save bypassed proposal review")
                h.evidence["approved_rejected"]=[a["id"],b["id"]]
                h.evidence["proposal_snapshot_seal"]=snap["seal_id"]
            require(snapshot(root)=={},"memory review mutated workspace")
        preserve(initial,records(h))
    finally:setting(str(old).lower()=="true")

def run_case(case,url,work_root,model,seed,*,attested=False,transport=None,timeout=240):
    if case not in IDS:raise ValueError(case)
    if transport is None:guard(url,work_root,attested)
    elif not isinstance(transport,httpx.MockTransport):raise ValueError("mock transport required")
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    if root.is_relative_to(Path(__file__).resolve().parents[3]):raise ValueError("workspace outside checkout required")
    rng=random.Random(seed)
    a,b=["FIX-"+f"{rng.getrandbits(80):020X}" for _ in range(2)]
    started=time.perf_counter();h=None;outcome="unavailable";errors=[]
    try:
        root.mkdir()
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            if case=="M06":proposals(h,a,b)
            else:{"H03":context,"H04":tool_history,"H06":skill_history,"H07":owner}[case](h,a)
        outcome="pass" if case in STRICT_IDS else "probe_pass"
    except ProbeFailure as exc:outcome="fail";errors.append(str(exc))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:errors.append("environment or adapter: "+type(exc).__name__)
    return {"id":case,"outcome":outcome,"full_agent_success":(outcome=="pass") if transport is None and case in STRICT_IDS and outcome in {"pass","fail"} else None,"lane":"mock_transport" if transport else "live",
            "failures":errors,"runs":h.runs if h else [],"evidence":h.evidence if h else {},"workspace":str(root),
            "fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3)}
