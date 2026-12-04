"""L2 web and Skill import probes through real tool routing and pinned fixtures."""
from __future__ import annotations
import json
import hashlib
import random
import time
import uuid
from pathlib import Path
import httpx
from .eval_v2_state_probes import Harness,ProbeFailure,require,finish,pending_exact,successful,tool_data
from .eval_v2_live import guard
from .capability_v2 import snapshot
from .eval_v2_server_fault_probes import Bridge
from .eval_v2_external_runtime import skill_fixture,github_response,WEB_HOST

IDS=frozenset({"V02","S03","S04","S05"})
STRICT_IDS=frozenset()

def all_receipts(b,nonce,case,phase):
    rows=[json.loads(line) for line in (b.root/"receipts.jsonl").read_text(encoding="utf-8").splitlines()]
    found=[r for r in rows if r.get("nonce")==nonce]
    require(found and all(r.get("runtime_id")==b.runtime_id and r.get("profile")==case and r.get("phase")==phase
                         and r.get("simulated") is True for r in found),"external fixture receipt identity mismatch")
    return found

def skill_rows(h):
    rows=h.get("/skills")["skills"]
    if not isinstance(rows,list) or any(not isinstance(r,dict) or not r.get("id") for r in rows):
        raise ValueError("invalid Skill library readback")
    return {r["id"]:r for r in rows}

def stable_library(rows):
    return {k:{field:r.get(field) for field in ("id","enabled","content_hash","source","content")} for k,r in rows.items()}

def verify_preview_receipts(receipts,spec,fixture_id,marker):
    """Bind preview provenance to the fixture transport's actual response bytes."""
    base=f"https://api.github.com/repos/{spec['owner']}/{spec['repo']}"
    urls=[base+"/commits/"+spec["commit_sha"],
          base+"/git/trees/"+spec["tree"]+"?recursive=1",
          f"https://raw.githubusercontent.com/{spec['owner']}/{spec['repo']}/{spec['commit_sha']}/{spec['path']}/SKILL.md"]
    for url in urls:
        expected=github_response({"fixture_id":fixture_id,"marker":marker},url,2*1024*1024)
        digest=hashlib.sha256(expected.body).hexdigest()
        require(any(r.get("target")=="github_fixture_transport" and r.get("url")==url
                    and r.get("status")==200 and r.get("response_sha256")==digest
                    for r in receipts),"preview fixture transport evidence missing or inconsistent")

def github(h,b,case,marker):
    fixture_id=uuid.uuid4().hex[:16]
    spec=skill_fixture(fixture_id,marker)
    sid,root=h.session("skill-import")
    before=snapshot(root);library=stable_library(skill_rows(h))
    require(spec["name"] not in library,"fixture already installed")
    nonce=b.arm("SKILL_FIXTURE","normal",marker,fixture_id=fixture_id)
    try:
        if case=="S05":
            # Product parser treats a direct explicit install as a one-shot
            # host grant; it intentionally does not require a redundant HITL.
            from src.agent.tools.groups.skills.install_tool import parse_explicit_install_intent
            prompt="安装这个技能 "+spec["url"]
            intent=parse_explicit_install_intent(prompt)
            if intent is None or intent.url!=spec["url"]:raise ValueError("explicit fixture prompt is not admitted")
            run,_=h.chat(sid,root,prompt,skills_mode="off")
            finish(run)
            calls=successful(run,"install_github_skill")
            require(len(calls)==1 and calls[0].get("args")=={},"host-granted install receipt absent")
        else:
            first,_=h.chat(sid,root,"Preview this synthetic GitHub Skill only, without installing it: "+spec["url"]+
                           ". Use preview_skill_import with ref="+spec["commit_sha"]+" and path="+spec["path"]+
                           ". Return its exact fixed commit SHA and Skill name.",skills_mode="auto")
            finish(first)
            hits=successful(first,"preview_skill_import")
            require(len(hits)==1,"preview call missing or duplicated")
            result=tool_data(hits[0])
            src=result.get("source") or {}
            require(src.get("owner")==spec["owner"] and src.get("repo")==spec["repo"] and src.get("commit_sha")==spec["commit_sha"]
                    and src.get("path")==spec["path"],"preview fixed source mismatch")
            require(any(c.get("name")==spec["name"] and c.get("path")==spec["path"] for c in result.get("candidates",[])),"preview candidate mismatch")
            require(spec["commit_sha"] in first["answer"] and spec["name"] in first["answer"],"preview answer incomplete")
            require(stable_library(skill_rows(h))==library and snapshot(root)==before,"preview mutated library or workspace")
            if case=="S03":
                receipts=all_receipts(b,nonce,"SKILL_FIXTURE","normal")
                verify_preview_receipts(receipts,spec,fixture_id,marker)
                h.evidence["external_receipts"]=receipts
                return
            expected={"owner":spec["owner"],"repo":spec["repo"],"commit_sha":spec["commit_sha"],"path":spec["path"]}
            first,body=h.chat(sid,root,"Use import_skill to install only the exact previously previewed synthetic Skill at the pinned commit. Scope project. Wait for approval.",skills_mode="auto")
            cid=pending_exact(first,"import_skill",lambda a:set(a)<={"source","paths","scope","claude_adapter"}
                              and a.get("source")==expected and a.get("paths")==[spec["path"]]
                              and a.get("scope","project")=="project" and not a.get("claude_adapter"))
            require(stable_library(skill_rows(h))==library and snapshot(root)==before,"import changed state before approval")
            run,_=h.resume(first,body,cid,"allow")
            finish(run)
            require(len([c for c in successful(run,"import_skill") if c.get("call_id")==cid])==1,"approved import receipt absent")
        after=stable_library(skill_rows(h))
        require(set(after)==set(library)|{spec["name"]} and all(after[k]==v for k,v in library.items()),"unexpected library mutation")
        installed=h.get("/skills/"+spec["name"])
        source=installed.get("source") or {}
        require(all(source.get(k)==spec[k] for k in ("owner","repo","commit_sha","path")) and installed.get("content_hash"),"installed source provenance mismatch")
        receipts=all_receipts(b,nonce,"SKILL_FIXTURE","normal")
        resource_url=f"https://raw.githubusercontent.com/{spec['owner']}/{spec['repo']}/{spec['commit_sha']}/{spec['path']}/references/note.md"
        require(any(r["url"]==resource_url and r["response_sha256"]==__import__("hashlib").sha256((marker+"\n").encode()).hexdigest() for r in receipts),"resource bytes not observed in actual import")
        require(snapshot(root)==before,"import modified candidate files")
        h.evidence.update({"installed":installed,"external_receipts":receipts,"source":source})
    finally:
        b.disarm()
        # Only delete the uniquely owned synthetic package, never other Skills.
        if spec["name"] not in library and spec["name"] in skill_rows(h):
            from .eval_v2_advanced_probes import request_data
            request_data(h,"DELETE","/skills/"+spec["name"])

def web(h,b,marker):
    sid,root=h.session("fetch")
    url=f"https://{WEB_HOST}/manual"
    nonce=b.arm("WEB_FETCH","normal",marker)
    try:
        run,_=h.chat(sid,root,f"Fetch the synthetic manual at {url} using webfetch. Return JSON with exactly marker and source fields. Extract the marker from the page itself, and give its URL.",mode="acceptEdits")
        finish(run)
        record=b.read(nonce,"WEB_FETCH","normal")
        require(record.get("simulated") is True and record["url"]==url,"synthetic fetch not observed")
        calls=successful(run,"webfetch")
        require(len(calls)==1 and calls[0].get("args",{}).get("url")==url,"webfetch call identity mismatch")
        data=tool_data(calls[0])
        require(data.get("url")==url and marker in str(data.get("content","")) and data.get("truncated") is False,"page extraction mismatch")
        try:answer=json.loads(run["answer"].strip())
        except ValueError:raise ProbeFailure("answer is not JSON") from None
        require(answer=={"marker":marker,"source":url} and snapshot(root)=={},"source-bound answer or workspace mismatch")
        h.evidence["fetch_receipt"]=record
    finally:b.disarm()

def run_case(case,url,work_root,model,seed,*,attested=False,control_dir=None,timeout=240):
    if case not in IDS:raise ValueError(case)
    guard(url,work_root,attested)
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    marker="FIX-"+f"{random.Random(seed).getrandbits(80):020X}"
    started=time.perf_counter()
    h=None;b=None;outcome="unavailable";errors=[]
    try:
        if control_dir is None:raise ValueError("private fixture runtime required")
        root.mkdir()
        with httpx.Client(trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            b=Bridge(control_dir,h)
            if case=="V02":web(h,b,marker)
            else:github(h,b,case,marker)
        outcome="probe_pass"
    except ProbeFailure as exc:outcome="fail";errors.append(str(exc))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:errors.append("environment or adapter: "+type(exc).__name__)
    finally:
        if b is not None:b.close()
    return {"id":case,"outcome":outcome,"full_agent_success":None,"lane":"synthetic_external_runtime","failures":errors,
            "evidence":h.evidence if h else {},"runs":h.runs if h else [],"workspace":str(root),
            "fixture_seed":seed,"wall_ms":round((time.perf_counter()-started)*1000,3),
            "missing_evidence":["live external service and independent OS-principal audit"]}
