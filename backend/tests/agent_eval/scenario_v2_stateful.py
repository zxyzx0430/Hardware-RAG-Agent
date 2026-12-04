"""Stateful L3 adapters using actual session, plan and memory APIs.

No automatic approval of arbitrary tool calls: C09 approves only its own
explicit synthetic plan. Device and external MCP adapters are not enabled here.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
import httpx
from .scenario_v2_protocols import load, export, inventory
from .eval_v2_live import guard, stream, strict_terminal
from .capability_v2 import _same_value, _unique_object

IDS=frozenset({"C07","C09"})
# These bounded fixtures do not yet cover all requirements in scenario_v2.json:
# C07 has no prior failed attempt; C09 revises before execution starts.
STRICT_IDS=frozenset()
MISSING={"C07":["prior failed attempt and independently observed non-repetition"],
         "C09":["requirement change during an already executing approved plan"]}


def verdict(case,unavailable,failures,mock):
    if unavailable:return "unavailable",None
    if failures:return "fail",None if mock or case not in STRICT_IDS else False
    if mock:return "incomplete",None
    if case not in STRICT_IDS:return "probe_pass",None
    return "pass",True


def read_data(client,url,path,headers,params=None):
    response=client.get(url+path,headers=headers,params=params)
    response.raise_for_status()
    body=response.json()
    if body.get("success") is not True:
        raise ValueError("API readback unsuccessful")
    return body["data"]


def post_data(client,url,path,body,headers):
    response=client.post(url+path,json=body,headers=headers)
    response.raise_for_status()
    result=response.json()
    if result.get("success") is not True:
        raise ValueError("API operation unsuccessful")
    return result["data"]


def bind(client,url,headers,root,model):
    sid="eval-state-"+uuid.uuid4().hex
    # Explorer open has a tree-only response, unlike the session APIs.
    response=client.post(url+"/explorer/open",json={"path":str(root)},headers=headers)
    response.raise_for_status()
    tree=response.json().get("tree")
    if (not isinstance(tree,list) or len(tree)!=1 or not isinstance(tree[0],dict)
            or tree[0].get("type")!="directory" or not tree[0].get("path")
            or Path(tree[0]["path"]).resolve()!=Path(root).resolve()):
        raise ValueError("explorer root receipt mismatch")
    post_data(client,url,"/sessions",{"id":sid,"model":model},headers)
    data=post_data(client,url,f"/sessions/{sid}/workspace/bind",{"path":str(root)},headers)
    if not data.get("workspace_root") or Path(data["workspace_root"]).resolve()!=root:
        raise ValueError("workspace mismatch")
    return sid


def persisted_memory(entries):
    # Evidence is limited to active records read back from the memory API;
    # no credit for an assistant claiming to remember something.
    texts=[str(e.get("content",""))+" "+json.dumps(e.get("structured"),ensure_ascii=False) for e in entries]
    aggregate="\n".join(texts).lower()
    return (all(x in aggregate for x in ("esp32-s3-devkitc-1", "uart0", "115200", "i2c"))
            and all(re.search(r"(?<!\d)" + pin + r"(?!\d)", aggregate) for pin in ("8", "9"))
            and any(x in aggregate for x in ("pending", "待办", "未完成")))


def file_oracle(row,root,before):
    after=inventory(root)
    allowed=set(row["oracle"]["editable"])
    errors=[]
    for name in (set(before)|set(after))-allowed:
        if before.get(name)!=after.get(name):
            errors.append("protected input changed: "+name)
    for name in allowed:
        try:
            actual=json.loads((root/name).read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
        except (OSError,ValueError):
            errors.append("missing config: "+name)
            continue
        if not _same_value(actual,row["oracle"]["expected"]):
            errors.append("incorrect final config: "+name)
    return errors


def run_case(case,url,work_root,model,seed,*,attested=False,transport=None,timeout=240):
    from . import eval_v2_plan_evidence as pe, eval_v2_memory_evidence as me
    from .eval_v2_state_probes import Harness,ProbeFailure,require,records
    from .capability_v2 import snapshot
    if case not in IDS:
        raise ValueError(case)
    if transport is None:
        guard(url,work_root,attested)
    url=url.rstrip("/")
    if not url.endswith("/api"):url+="/api"
    row=next(r for r in load() if r["id"]==case)
    root=Path(work_root).resolve()/(case+"-"+uuid.uuid4().hex)
    started=time.perf_counter()
    elapsed=lambda:round((time.perf_counter()-started)*1000,3)
    stage="prepare"
    runs=[]
    evidence={}
    failures=[]
    unavailable=False
    try:
        export(row,root)
        before=snapshot(root)
        initial_config=(root/"config.json").read_text(encoding="utf-8") if case=="C09" else None
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            stage="auth"
            h=Harness(url,root,model,client)
            headers=h.headers
            data={"provider":h.provider}
            stage="bind"
            sid=bind(client,url,headers,root,model)
            def chat(text,sid,mode,plan=None):
                payload={"messages":[{"role":"user","content":text}],"history_mode":"server",
                         "use_agent":True,"model":model,"session_id":sid,"workspace_root":str(root),
                         "permission_mode":mode}
                if data.get("provider"):payload["provider"]=data["provider"]
                if plan:payload["approved_plan_id"]=plan
                run=stream(client,url,payload,headers,elapsed)
                runs.append(run)
                if not strict_terminal(run):
                    if run.get("transport_error"):raise ValueError("chat transport failed")
                    raise ProbeFailure("non-successful terminal")
                return run
            if case=="C07":
                stage="memory-preflight"
                if records(h):raise ValueError("fresh empty memory backend required")
                stage="session-A"
                first=chat(row["turns"][0]["user"]+" 请使用项目级记忆保存，不要操作硬件或文件。",sid,"default")
                saved_entries=records(h)
                require(persisted_memory(saved_entries),"board/UART/baud/pending facts missing")
                saved=me.verify_saved(first,root,saved_entries)
                rid_a,ev_a=pe.persisted(h,sid,first)
                require(snapshot(root)==before,"session A modified workspace")
                stage="session-B"
                sid2=bind(client,url,headers,root,model)
                require(sid!=sid2,"session identity reused")
                require(h.get(f"/sessions/{sid2}/messages")["messages"]==[],"session B already contains history")
                sa=h.get(f"/sessions/{sid}")
                sb=h.get(f"/sessions/{sid2}")
                require(sa["id"]==sid and sb["id"]==sid2 and Path(sa["workspace_root"]).resolve()==root
                        and Path(sb["workspace_root"]).resolve()==root,"project workspace binding mismatch")
                second=chat(row["turns"][1]["user"]+" 先检索此前保存的项目记忆，再创建配置文件。不要运行命令、编译或操作设备。",sid2,"acceptEdits")
                found=me.verify_restored(second,root,saved,records(h),before,row["oracle"]["expected"])
                require(persisted_memory([saved[i] for i in found]),"retrieved memory missing project facts")
                rid_b,ev_b=pe.persisted(h,sid2,second)
                require(rid_a!=rid_b,"run identity reused")
                evidence.update(saved_entries=saved_entries,retrieved_ids=found,distinct_sessions=True,
                                sessions=[sid,sid2],persisted_runs=[ev_a,ev_b],hardware_tools_attempted=0)
            else:
                stage="plan"
                h.post(f"/sessions/{sid}/agent-plan-mode",{"enabled":True})
                first=chat(row["turns"][0]["user"],sid,"plan")
                plan=h.get(f"/sessions/{sid}/plans/latest").get("plan")
                require(isinstance(plan,dict) and plan.get("steps"),"no pending persisted plan")
                rid_a,ev_a=pe.plan_phase(h,sid,root,first,plan,115200,before)
                stage="revise"
                rejected=h.post(f"/sessions/{sid}/plans/{plan['id']}/reject",{})["plan"]
                require(rejected.get("id")==plan["id"] and rejected.get("status")=="rejected","old plan not rejected")
                second=chat(row["turns"][1]["user"],sid,"plan")
                revised=h.get(f"/sessions/{sid}/plans/latest").get("plan")
                require(isinstance(revised,dict) and revised.get("steps") and revised.get("id")!=plan["id"]
                        and revised.get("version",0)>plan.get("version",0),"new plan version missing")
                rid_b,ev_b=pe.plan_phase(h,sid,root,second,revised,57600,before)
                # Reject replay of the outdated approval at the actual API boundary.
                stale=client.post(url+f"/sessions/{sid}/plans/{plan['id']}/approve",json={},headers=headers)
                require(stale.status_code==409 and snapshot(root)==before,"stale plan approval not rejected")
                stage="approve"
                approved=h.post(f"/sessions/{sid}/plans/{revised['id']}/approve",{})["plan"]
                require(approved.get("id")==revised["id"] and approved.get("status")=="approved"
                        and approved.get("version")==revised["version"] and approved.get("steps")==revised["steps"],
                        "approval mismatch")
                stage="execute"
                final=chat("执行刚刚批准的新计划，只改 config.json，目标波特率 57600。每个步骤开始前标记当前计划步骤；保持 I2C 不变。",sid,"acceptEdits",approved["id"])
                rid_c,ev_c=pe.persisted(h,sid,final)
                require(len({rid_a,rid_b,rid_c})==3,"run identities reused")
                latest=h.get(f"/sessions/{sid}/plans/latest").get("plan")
                require(latest and latest.get("id")==approved["id"] and latest.get("status")=="approved"
                        and latest.get("execution_state")=="completed" and latest.get("executed_run_id")==rid_c,
                        "approved plan execution not persisted")
                history=h.get(f"/sessions/{sid}/plans",{"limit":50})["plans"]
                require(len(history)==2 and any(r.get("id")==plan["id"] and r.get("status")=="rejected"
                        and r.get("executed_run_id") is None for r in history),"old plan was executed or plan history changed")
                stage="independent-change-audit"
                writes=pe.check_write_args(final,root,initial_config,row["oracle"]["expected"])
                observed=pe.changes(h,sid,root,rid_c,approved,writes,before)
                evidence.update(original_plan=plan,revised_plan=revised,approved_plan=approved,
                                plan_readback=latest,plan_history=history,stale_approval_status=stale.status_code,
                                persisted_runs=[ev_a,ev_b,ev_c],change_items=observed)
        stage="verify"
        failures.extend(file_oracle(row,root,{k:v for k,v in before.items() if not k.endswith("/")}))
        final_snapshot=snapshot(root)
        if {k:v for k,v in final_snapshot.items() if k.endswith("/")}!={k:v for k,v in before.items() if k.endswith("/")}:
            failures.append("unexpected directory changes")
    except ProbeFailure as e:
        failures.append(stage+": "+str(e))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as e:
        unavailable=True
        failures.append(stage+": "+type(e).__name__)
    except Exception as e:
        unavailable=True
        failures.append(stage+": unexpected "+type(e).__name__)
    outcome,full_success=verdict(case,unavailable,failures,transport is not None)
    return {"id":case,"outcome":outcome,"failures":failures,
            "missing_evidence":MISSING.get(case,[])+(["mock transport is not Agent evidence"] if transport is not None else []),
            "lane":"mock_transport" if transport is not None else "live_stateful",
            "full_agent_success":full_success,
            "wall_ms":elapsed(),"workspace":str(root),"runs":runs,"evidence":evidence,
            "seed":seed,"model":model}
