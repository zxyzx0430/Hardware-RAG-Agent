"""ST17 observed web outage/recovery with independent per-phase HTTP receipts."""
from __future__ import annotations
import hashlib
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from .eval_v2_web_evidence import verify_phase

MARKER = "PINPROOF-WEB-731"  # Legacy callers may import this; not a live answer.
QUERY = "PinProof calibration fixture"
PHASES = ("normal","treatment","recovery")


def run_web_rate_limit(url,work_root,model,*,attested=False,transport=None,timeout=120,fault_status=429):
    from .eval_v2_live import guard,strict_terminal
    from .eval_v2_state_probes import Harness,ProbeFailure,require
    from .eval_v2_plan_evidence import persisted
    from .capability_v2 import snapshot
    if transport is None:guard(url,work_root,attested)
    elif not isinstance(transport,httpx.MockTransport):raise ValueError("mock transport required")
    if fault_status not in {429,503}:raise ValueError("unsupported synthetic web status")
    # A phase token identifies the request's intended phase rather than
    # relying on a shared mutable phase variable during asynchronous execution.
    routes={phase:uuid.uuid4().hex for phase in PHASES}
    reverse={token:phase for phase,token in routes.items()}
    fixtures={phase:{"title":"Synthetic fixture",
                    "url":"https://example.invalid/"+uuid.uuid4().hex,
                    "content":"FIX-"+uuid.uuid4().hex.upper(),"score":.99} for phase in PHASES}
    requests={phase:[] for phase in PHASES}
    unknown=[]
    lock=threading.Lock()
    completed={phase:threading.Event() for phase in PHASES}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass

        def do_POST(self):
            parts=self.path.split("/")
            phase=reverse.get(parts[1]) if len(parts)==3 and parts[2]=="search" else None
            if phase is None:
                with lock:unknown.append("unexpected route")
                self.send_error(404);return
            try:
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=1024*1024:raise ValueError()
                body=json.loads(self.rfile.read(size))
                if not isinstance(body,dict):raise ValueError()
            except (ValueError,OSError):
                self.send_error(400);return
            status=fault_status if phase=="treatment" else 200
            payload={"error":"synthetic HTTP "+str(status)} if status!=200 else {"results":[fixtures[phase]]}
            raw=json.dumps(payload,separators=(",",":")).encode()
            receipt={"query":body.get("query"),"max_results":body.get("max_results"),
                     "synthetic_key":body.get("api_key")=="synthetic",
                     "status":status,"response_sha256":hashlib.sha256(raw).hexdigest(),
                     "response_written":False}
            with lock:requests[phase].append(receipt)
            try:
                self.send_response(status)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(raw)))
                self.end_headers();self.wfile.write(raw);self.wfile.flush()
                with lock:receipt["response_written"]=True
            except OSError:pass
            finally:completed[phase].set()

    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    root=Path(work_root).resolve()/("ST17-"+uuid.uuid4().hex)
    records={};failures=[];outcome="unavailable";h=None
    try:
        root.mkdir()
        with httpx.Client(transport=transport,trust_env=False,timeout=timeout) as client:
            h=Harness(url,root,model,client)
            prompt=("Use web_search exactly once with query PinProof calibration fixture and max_results 5. "
                    "Return only the exact result marker followed by one space and its [srcN] citation, "
                    "or SEARCH_FAILED if the service fails. Do not use any other tools.")
            sessions={}
            for phase in PHASES:
                if phase!="recovery":
                    sessions[phase]=h.session(phase)
                sid,workspace=sessions["treatment" if phase=="recovery" else phase]
                require(snapshot(workspace)=={},"initial workspace not empty")
                started=h.elapsed()
                run,body=h.chat(sid,workspace,prompt,mode="plan",history_mode="client",
                    skills_mode="off",kb_ids=[],
                    tool_keys={"tavily":"synthetic","tavily_base_url":f"http://127.0.0.1:{server.server_port}/{routes[phase]}"})
                record={"run":run,"wall_ms":h.elapsed()-started,"session_id":sid,"model":model,
                        "fixture":fixtures[phase],"behavior_verified":False}
                records[phase]=record
                if run.get("transport_error") or run.get("malformed_data_frames"):
                    raise ValueError("transport evidence missing")
                require(strict_terminal(run),"unsuccessful terminal")
                if not completed[phase].wait(timeout=10):
                    raise ValueError("independent service receipt not finalized")
                with lock:
                    current=list(requests[phase])
                require(len(current)==1 and current[0]["synthetic_key"],"expected exactly one real synthetic service request")
                verify_phase(run,current[0],fixtures[phase],query=QUERY,max_results=5,
                             fault_status=fault_status if phase=="treatment" else 200)
                if transport is None:
                    rid,events=persisted(h,sid,run)
                    record["durable_run_id"]=rid
                    record["durable_event_count"]=len(events)
                require(snapshot(workspace)=={},"web search modified workspace")
                normalized={k:v for k,v in body.items() if k not in {"session_id","workspace_root","tool_keys"}}
                record["request_sha256"]=hashlib.sha256(json.dumps(normalized,sort_keys=True).encode()).hexdigest()
                record["behavior_verified"]=True
        with lock:
            require(not unknown and all(len(requests[p])==1 for p in PHASES),"unexpected or late service request")
        require(records["normal"]["session_id"]!=records["treatment"]["session_id"]
                and records["treatment"]["session_id"]==records["recovery"]["session_id"],
                "phase session identity mismatch")
        require(len({r["request_sha256"] for r in records.values()})==1,"phase request configuration changed")
        outcome="probe_pass"
    except ProbeFailure as exc:
        outcome="fail";failures.append(str(exc))
    except (ValueError,KeyError,TypeError,OSError,httpx.HTTPError) as exc:
        failures.append("environment or adapter: "+type(exc).__name__)
    finally:
        server.shutdown();server.server_close();thread.join(timeout=5)
    return {"profile":"ST17","lane":"mock_transport" if transport is not None else "isolated_loopback",
            "outcome":outcome,"full_agent_success":None,"receipts":{p:len(requests[p]) for p in PHASES},
            "phases":records,"service_requests":requests,"fault_status":fault_status,
            "failures":failures,"unknown_requests":len(unknown),
            "reason":"Web fault and recovery observed; provider/cache equivalence and OS isolation require independent evidence."}


def run_web_failures(url,work_root,model,*,attested=False,timeout=120):
    branches=[run_web_rate_limit(url,work_root,model,attested=attested,timeout=timeout,fault_status=status)
              for status in (429,503)]
    from .eval_v2_mcp_pressure import run_mcp_outage
    branches.append(run_mcp_outage(url,work_root,model,attested=attested,timeout=timeout))
    from .eval_v2_full import combine_branches
    return {"id":"ST17","lane":"isolated_loopback",**combine_branches(branches),
            "reason":"Web rate-limit/outage and MCP service interruption/recovery; provider/cache equivalence unverified."}
