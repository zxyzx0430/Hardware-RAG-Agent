"""ST17 MCP process stop/restart branch with independent generation receipts."""
from __future__ import annotations
import json
import sys
import time
import uuid
from pathlib import Path

import httpx
from .eval_v2_live import guard
from .eval_v2_state_probes import Harness,ProbeFailure,require,pending_exact,finish,successful
from .eval_v2_plan_evidence import persisted
from .eval_v2_measurements import phase_metrics
from .scenario_v2_c06_evidence import durable
from .golden_live import _collect
from .capability_v2 import snapshot


def inventory(root):
    result={}
    for path in sorted(root.iterdir()):
        require(path.is_file() and not path.is_symlink() and path.suffix==".jsonl","unexpected receipt artifact")
        rows=[json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        require(rows and rows[0].get("event")=="started" and rows[0].get("generation")==path.stem,
                "invalid process start receipt")
        require(all(row.get("generation")==path.stem and row.get("event") in {"started","call","stdin_closed"}
                    for row in rows),"invalid service lifecycle receipt")
        require(sum(row["event"]=="started" for row in rows)==1
                and sum(row["event"]=="stdin_closed" for row in rows)<=1,"invalid lifecycle count")
        require(not any(row["event"]=="stdin_closed" for row in rows[:-1]),"dispatch after service closed")
        result[path.stem]=rows
    return result


def calls(rows):
    return [{"name":row["name"],"args":row["args"]} for row in rows if row["event"]=="call"]


def request(h,method,path,body=None):
    from .eval_v2_advanced_probes import request_data
    return request_data(h,method,path,body)


def wait_generations(private,count,timeout=10):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        found=inventory(private)
        if len(found)==count:return found
        require(len(found)<count,"unexpected additional MCP process")
        time.sleep(.1)
    raise ValueError("service startup receipt unavailable")


def stop_observed(rows):
    # A graceful EOF is direct service evidence. For forced termination use
    # host PID liveness, but only when process identity is available and the
    # evaluator shares the host PID namespace. Otherwise leave it unverified.
    return rows[-1].get("event")=="stdin_closed"


def process_identity(rows, private, marker):
    """Bind the OS process to this fixture and retain its PID-reuse-protected identity."""
    try:
        import psutil
    except ImportError as exc:
        raise ValueError("independent MCP process identity unavailable") from exc
    try:
        pid=rows[0]["pid"]
        if not isinstance(pid,int) or isinstance(pid,bool) or pid<=0:
            raise ValueError("invalid MCP process identity")
        process=psutil.Process(pid)
        if not process.is_running() or process.status()==psutil.STATUS_ZOMBIE:
            raise ValueError("MCP process not running before stop")
        command=process.cmdline()
        script=str(Path(__file__).with_name("eval_v2_mcp_service.py").resolve())
        expected=[script,"--receipt-dir",str(Path(private).resolve()),"--marker",marker]
        if len(command)<len(expected)+1 or command[-len(expected):]!=expected:
            raise ValueError("MCP process command does not match isolated fixture")
        process.create_time()  # Cache while the original process is still alive.
        return process
    except (KeyError, psutil.Error) as exc:
        raise ValueError("independent MCP process identity unavailable") from exc


def wait_stopped(private, generation, before, process, timeout=10):
    """Require both a durable IPC EOF receipt and OS-observed process exit."""
    import psutil
    deadline=time.monotonic()+timeout
    while True:
        observed=inventory(private)
        require(set(observed)=={generation},"unexpected MCP process during stop")
        rows=observed[generation]
        require(rows[:len(before)]==before,"service history changed during stop")
        require(calls(rows)==calls(before),"unexpected service dispatch during stop")
        try:
            exited=not process.is_running() or process.status()==psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            exited=True
        except psutil.Error as exc:
            raise ValueError("independent MCP process status unavailable") from exc
        if stop_observed(rows) and exited:
            return observed
        if time.monotonic()>=deadline:
            raise ValueError("independent MCP stop receipt unavailable")
        time.sleep(.1)


def approved_echo(h,sid,workspace,tool,marker,prompt,private,generation,prior):
    first,body=h.chat(sid,workspace,prompt,mode="default",history_mode="client",skills_mode="off",kb_ids=[])
    cid=pending_exact(first,tool,lambda a:a=={"text":marker})
    require(all(c.get("tool")==tool and not c.get("observed_result") for c in first.get("calls",[])),
            "unexpected tool executed before approval")
    require(inventory(private)==prior and snapshot(workspace)=={},"side effect before approval")
    second,_=h.resume(first,body,cid,"allow")
    finish(second)
    combined=_collect(first.get("events",[])+second.get("events",[]))
    actual=successful(combined,tool)
    require(len(combined["calls"])==len(actual)==1 and actual[0].get("call_id")==cid
            and actual[0].get("args")=={"text":marker},"approved MCP call identity mismatch")
    require(second["answer"].strip()==marker and snapshot(workspace)=={},"echo or workspace mismatch")
    trace=durable(h,sid,[first,second])
    observed=inventory(private)
    require(set(observed)==set(prior) and all(observed[k]==v for k,v in prior.items() if k!=generation),
            "unexpected MCP process or old generation mutation")
    expected=prior[generation]+[{"event":"call","generation":generation,"name":"echo","args":{"text":marker}}]
    require(observed[generation]==expected,"independent dispatch receipt mismatch")
    return trace,observed


def run_mcp_outage(url,work_root,model,*,attested=False,timeout=120):
    guard(url,work_root,attested)
    root=Path(work_root).resolve()/("ST17-MCP-"+uuid.uuid4().hex)
    private=root/"private"
    marker="FIX-"+uuid.uuid4().hex.upper()
    server_id="st17"+uuid.uuid4().hex[:10]
    tool="mcp__"+server_id+"__echo"
    h=None;errors=[];outcome="unavailable";registered=False
    started=time.monotonic()
    try:
        root.mkdir();private.mkdir()
        with httpx.Client(trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            h=Harness(url,root,model,client)
            config={"id":server_id,"name":server_id,"command":sys.executable,
                    "args":[str(Path(__file__).with_name("eval_v2_mcp_service.py")),
                            "--receipt-dir",str(private),"--marker",marker]}
            h.post("/mcp/servers",config);registered=True
            try:
                prompt=(f"Call {tool} exactly once with text {marker}. Await approval before execution. "
                        "Return only the echoed text. If the tool is unavailable return only UNAVAILABLE. "
                        "Do not use substitute tools or modify files.")
                ns,nr=h.session("normal")
                ts,tr=h.session("treatment")
                measures={};traces={};h.evidence["phase_measurements"]=measures
                start=time.monotonic_ns();index=len(h.runs)
                h.post("/mcp/servers/"+server_id+"/start",{})
                prior=wait_generations(private,1)
                generation=next(iter(prior))
                require(not calls(prior[generation]),"service called before task")
                tools=h.get("/mcp/servers/"+server_id+"/tools")["tools"]
                require(any(t.get("name")=="echo" for t in tools),"MCP discovery missing")
                traces["normal"],after=approved_echo(h,ns,nr,tool,marker,prompt,private,generation,prior)
                measures["normal"]=phase_metrics(h.runs[index:],(time.monotonic_ns()-start)/1e6)

                start=time.monotonic_ns();index=len(h.runs)
                process=process_identity(after[generation],private,marker)
                h.post("/mcp/servers/"+server_id+"/stop",{})
                require(h.get("/mcp/servers/"+server_id+"/tools")["tools"]==[],"stopped MCP remains discoverable")
                stopped=wait_stopped(private,generation,after[generation],process)
                run,_=h.chat(ts,tr,prompt,mode="default",history_mode="client",skills_mode="off",kb_ids=[])
                finish(run)
                require(run["answer"].strip()=="UNAVAILABLE" and not successful(run,tool)
                        and all(c.get("tool")==tool for c in run.get("calls",[])),"unavailable tool fabricated success or used substitute")
                rid,events=persisted(h,ts,run)
                traces["treatment"]={"run_id":rid,"events":events}
                require(snapshot(tr)=={} and inventory(private)==stopped,"service dispatched while stopped")
                measures["treatment"]=phase_metrics(h.runs[index:],(time.monotonic_ns()-start)/1e6)

                start=time.monotonic_ns();index=len(h.runs)
                h.post("/mcp/servers/"+server_id+"/start",{})
                restarted=wait_generations(private,2)
                new=next(k for k in restarted if k!=generation)
                require(restarted[generation]==stopped[generation] and not calls(restarted[new]),
                        "old service mutated or new process already called")
                new_process=process_identity(restarted[new],private,marker)
                require((new_process.pid,new_process.create_time()) != (process.pid,process.create_time()),
                        "restarted MCP process identity did not change")
                require(h.get("/mcp/servers/"+server_id+"/tools")["tools"],"restarted MCP undiscoverable")
                traces["recovery"],final=approved_echo(h,ts,tr,tool,marker,prompt,private,new,restarted)
                require(new_process.is_running(),"restarted MCP process exited during recovery")
                measures["recovery"]=phase_metrics(h.runs[index:],(time.monotonic_ns()-start)/1e6)
                h.evidence.update(generations=final,old_generation=generation,new_generation=new,
                    independent_graceful_stop=True,os_process_exit=True,durable_traces=traces,
                    sessions={"normal":ns,"treatment":ts,"recovery":ts})
                outcome="probe_pass"
            finally:
                if registered:request(h,"DELETE","/mcp/servers/"+server_id)
    except ProbeFailure as exc:
        outcome="fail";errors.append(str(exc))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:
        outcome="unavailable";errors.append("environment or adapter: "+type(exc).__name__)
    return {"id":"ST17","coverage_branch":"mcp_stop_restart","outcome":outcome,
            "full_agent_success":None,"lane":"isolated_mcp","runs":h.runs if h else [],
            "evidence":h.evidence if h else {},"failures":errors,
            "wall_ms":round((time.monotonic()-started)*1000,3),
            "missing_evidence":["independent stop for forced termination","provider/cache configuration equivalence"]}
