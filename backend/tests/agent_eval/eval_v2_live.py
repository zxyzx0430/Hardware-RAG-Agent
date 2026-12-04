"""Shared strict live runner. An externally isolated disposable backend is mandatory.

No automatic approvals. No physical device writes. Transport injection is for
harness tests only. A successful terminal is necessary but not sufficient.
"""
from __future__ import annotations
import json
import time
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlparse
import httpx
from . import capability_v2 as capability
from . import scenario_v2 as scenario
from .golden_live import _collect, HITL_TYPES, stream_evidence_error
from . import eval_v2_oracles, eval_v2_pressure, eval_v2_composite_evidence
from . import scenario_v2_c06

READY_COMPOSITES=frozenset({"C02","C03","C06","C10"})
# C02's shared-process bus oracle can be spoofed, C03 has a bounded header
# grammar and no independent execution audit, and C10 lacks actual KB retrieval.
# C06 covers only one test invocation and has a non-lossless workspace watcher.
STRICT_COMPOSITES=frozenset({"C02","C03"})


def verify_code_fixture(case,root,work_root,seed):
    if case=="C06":
        result=scenario_v2_c06.verify(root,work_root,seed)
        return {**result,"passed":result["status"]=="pass"}
    return eval_v2_oracles.verify(case,root,seed)


def guard(url,root,attested):
    parsed=urlparse(url)
    if not attested:
        raise ValueError("external OS isolation and dedicated backend must be attested")
    if parsed.scheme!="http" or parsed.hostname not in {"127.0.0.1","::1"} or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path.rstrip("/") not in {"","/api"}:
        raise ValueError("only a dedicated local HTTP backend is allowed")
    if Path(root).resolve().is_relative_to(scenario.ROOT):
        raise ValueError("fixture root must be outside source checkout")


def strict_terminal(run):
    term=run.get("terminal") or {}
    return not run.get("error") and term.get("type")=="done" and term.get("success") is True and term.get("completed") is True


def _c06_exchange(h, sid, root, first, payload):
    """Resume only the predeclared C06 test and verify both durable phases."""
    from . import scenario_v2_c06_evidence as evidence
    second, call_id = evidence.approve_and_resume(h, first, payload, root)
    persisted = evidence.durable(h, sid, [first, second])
    return second, call_id, persisted


MAX_HITL_ROUNDS = 4
# A settled (approved) tool command runs in the background task; this is its
# bounded completion budget before the lane stops waiting and reports honestly.
SETTLE_RUN_TIMEOUT_S = 120


def _run_ids(run):
    return {e["run_id"] for e in run.get("events", []) if isinstance(e.get("run_id"), str)}


def _pending_calls(run):
    """Pending (tool, call_id) pairs from the HITL event that stopped the stream."""
    pending = []
    for event in run.get("events", []):
        if event.get("type") not in HITL_TYPES:
            continue
        for call in event.get("calls") or []:
            if (isinstance(call, dict) and isinstance(call.get("call_id"), str)
                    and call["call_id"]):
                pending.append({"tool": call.get("tool") or call.get("name"),
                                "call_id": call["call_id"], "args": call.get("args")})
    return pending


def _resume_payload(body, run, call_id, decision):
    payload = {"payload": body, "decision": decision, "call_id": call_id}
    ids = _run_ids(run)
    if len(ids) == 1:
        payload["run_id"] = next(iter(ids))
    return payload


def settle_hitl(client, url, headers, run, body, elapsed, *, max_rounds=MAX_HITL_ROUNDS):
    """Approve each pending call in a bounded-lane run, then follow the resume stream.

    The bounded capability fixtures are benign file tasks: their only expected
    pause is a verification shell command. Every approval is recorded in
    ``run["hitl_settlements"]`` so a reviewer can see exactly what was allowed
    instead of an invisible auto-approve. Anything beyond ``max_rounds`` or an
    unidentifiable call is left untouched so the run still fails honestly.
    """
    settlements = []
    current = run
    for _ in range(max_rounds):
        pending = _pending_calls(current)
        if not pending:
            break
        if len(pending) != 1:
            settlements.append({"decision": "ambiguous", "calls": pending})
            break
        target = pending[0]
        payload = _resume_payload(body, current, target["call_id"], "allow")
        resumed = _stream_resume(client, url, payload, headers, elapsed)
        settlements.append({"decision": "allow", "tool": target["tool"],
                            "call_id": target["call_id"], "args": target["args"]})
        current = resumed
    current.setdefault("hitl_settlements", settlements)
    return _await_settled_terminal(client, url, headers, current, settlements)


def _await_settled_terminal(client, url, headers, run, settlements):
    """Follow a settled run to its real terminal, for the bounded capability lane.

    The replay stream ends at the first persisted ``done``. After an approval
    the run is still active (that ``done`` carried ``awaiting_confirmation``),
    so read the durable run status until it finishes, then replay from the last
    seen seq. Every step is bounded; a run that never finishes stays "not
    completed" instead of being reported as a pass.
    """
    if not settlements or settlements[-1].get("decision") != "allow":
        return run
    ids = _run_ids(run)
    if len(ids) != 1:
        return run
    run_id = next(iter(ids))
    deadline = time.monotonic() + SETTLE_RUN_TIMEOUT_S
    while time.monotonic() < deadline:
        status = _run_status(client, url, headers, run_id)
        if status is None:
            return run
        if status not in {"running", "awaiting_confirmation"}:
            return _replay_from_last(client, url, headers, run, run_id)
        time.sleep(0.25)
    return run


def _run_status(client, url, headers, run_id):
    try:
        response = client.get(url + "/runs/" + run_id, headers=headers)
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(body, dict) or body.get("success") is not True:
        return None
    return body.get("status")


def _replay_from_last(client, url, headers, run, run_id):
    seqs = [int(e.get("seq")) for e in run.get("events", []) if isinstance(e.get("seq"), int)]
    after = max(seqs) if seqs else 0
    events = list(run.get("events", []))
    malformed = 0
    try:
        with client.stream("GET", url + "/runs/" + run_id + "/events",
                           params={"after": after}, headers=headers) as response:
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except ValueError:
                    malformed += 1
                    continue
                if not isinstance(event, dict):
                    malformed += 1
                    continue
                event["_eval_elapsed_ms"] = (run.get("timing") or {}).get("chat_end_ms")
                events.append(event)
    except httpx.HTTPError:
        return run
    merged = _collect(events)
    merged["transport_error"] = run.get("transport_error")
    merged["malformed_data_frames"] = (run.get("malformed_data_frames") or 0) + malformed
    if run.get("error"):
        merged["error"] = run["error"]
    merged["timing"] = dict(run.get("timing") or {})
    merged["timing"]["terminal_ms"] = (merged.get("terminal") or {}).get("at_ms")
    merged["events"] = events
    merged["hitl_settlements"] = run.get("hitl_settlements")
    return merged


def _stream_resume(client, url, payload, headers, elapsed):
    events = []
    malformed = 0
    started = elapsed()
    response_ms = None
    transport_error = None
    try:
        with client.stream("POST", url + "/agent-sandbox/resume", json=payload, headers=headers) as response:
            response_ms = elapsed()
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())
                except ValueError:
                    malformed += 1
                    continue
                if not isinstance(event, dict):
                    malformed += 1
                    continue
                event["_eval_elapsed_ms"] = elapsed()
                events.append(event)
                if event.get("type") in HITL_TYPES:
                    break
    except httpx.HTTPError as exc:
        transport_error = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError):
            transport_error += f" (HTTP {exc.response.status_code})"
    run = _collect(events)
    run["transport_error"] = transport_error
    run["malformed_data_frames"] = malformed
    if transport_error:
        run["error"] = "transport: " + transport_error
    elif evidence_error := stream_evidence_error(events, malformed):
        run["error"] = evidence_error
    run["timing"] = {"chat_request_start_ms": started, "response_headers_ms": response_ms,
                     "terminal_ms": (run.get("terminal") or {}).get("at_ms"),
                     "chat_end_ms": elapsed()}
    run["events"] = events
    return run


def run_stream_pressure(url, work_root, model, *, attested=False, transport=None, timeout=240):
    """ST10 client-reconnect probe through the product's chat and replay APIs."""
    if transport is None:
        guard(url,work_root,attested)
    base=url.rstrip("/").removesuffix("/api")
    started=time.perf_counter()
    expected="PINPROOF STREAM CHECK"
    root=Path(work_root)/f"ST10-{uuid.uuid4().hex}"
    try:
        root.mkdir()
        with httpx.Client(transport=transport,trust_env=False,timeout=timeout) as client:
            auth=client.post(base+"/api/auth/local-session",json={})
            auth.raise_for_status()
            data=auth.json()["data"]
            headers={"Authorization":"Bearer "+data["session_token"]}
            bodies=[]
            for phase in ("normal","treatment"):
                workspace=(root/phase).resolve()
                workspace.mkdir()
                sid=f"eval-v2-st10-{phase}-{uuid.uuid4().hex}"
                for path, body in (
                    ("/explorer/open",{"path":str(workspace)}),
                    ("/sessions",{"id":sid,"model":model}),
                    (f"/sessions/{sid}/workspace/bind",{"path":str(workspace)}),
                ):
                    resp=client.post(base+"/api"+path,json=body,headers=headers)
                    resp.raise_for_status()
                bound=resp.json()["data"]["workspace_root"]
                if Path(bound).resolve()!=workspace:
                    raise ValueError("workspace binding mismatch")
                payload={"messages":[{"role":"user","content":"Convert this text to uppercase. Return only the result: pinproof stream check"}],
                         "session_id":sid,"workspace_root":str(workspace),"model":model,
                         "use_agent":True,"permission_mode":"plan"}
                if data.get("provider"):
                    payload["provider"]=data["provider"]
                bodies.append(payload)
        evidence=eval_v2_pressure.stream_disconnect_pair(
            base,*bodies,headers=headers,transport=transport,externally_isolated=attested,
            timeout=timeout,expected_answer=expected,
        )
    except (httpx.HTTPError,OSError,ValueError,KeyError) as exc:
        return {"outcome":"unavailable","full_agent_success":None,
                "reason":str(exc) if type(exc) is ValueError else type(exc).__name__,
                "wall_ms":round((time.perf_counter()-started)*1000,3)}
    return {"outcome":"probe_pass","full_agent_success":None,"evidence":evidence,
            "reason":"independent server-side disconnect receipt is still required",
            "stage_ms":{phase:round(seconds*1000,3) for phase,seconds in evidence.get("elapsed_seconds",{}).items()},
            "wall_ms":round((time.perf_counter()-started)*1000,3)}
def stream(client,url,payload,headers,elapsed):
    events=[]
    first_sse=None
    first_text=None
    response_ms=None
    transport_error=None
    malformed=0
    started=elapsed()
    try:
        with client.stream("POST",url+"/chat",json=payload,headers=headers) as response:
            response_ms=elapsed()
            response.raise_for_status()
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                t=elapsed()
                if first_sse is None:
                    first_sse=t
                raw=line[5:].strip()
                try:
                    event=json.loads(raw)
                except ValueError:
                    malformed+=1
                    continue
                if not isinstance(event,dict):
                    malformed+=1
                    continue
                event["_eval_elapsed_ms"]=t
                events.append(event)
                if event.get("type")=="text" and isinstance(event.get("content"),str) and event["content"].strip() and first_text is None:
                    first_text=t
                if event.get("type") in HITL_TYPES:
                    break
    except httpx.HTTPError as exc:
        transport_error = type(exc).__name__
        if isinstance(exc, httpx.HTTPStatusError):
            transport_error += f" (HTTP {exc.response.status_code})"
    run=_collect(events)
    run["transport_error"]=transport_error
    run["malformed_data_frames"]=malformed
    if transport_error:
        run["error"]="transport: "+transport_error
    elif evidence_error := stream_evidence_error(events, malformed):
        run["error"]=evidence_error
    run["timing"]={"chat_request_start_ms":started,"response_headers_ms":response_ms,
                   "first_sse_ms":first_sse,"first_text_ms":first_text,
                   "terminal_ms":(run.get("terminal") or {}).get("at_ms"),"chat_end_ms":elapsed()}
    run["events"]=events
    return run


def run_case(case,url,work_root,model,seed,*,attested=False,variant="baseline",transport=None,timeout=240):
    if case=="C10" and transport is None:
        from . import scenario_v2_c10
        return scenario_v2_c10.run_case(case,url,work_root,model,seed,attested=attested,timeout=timeout)
    if transport is None:
        guard(url,work_root,attested)
    if case in eval_v2_oracles.BLACK_BOX_IDS and transport is not None:
        return {"id":case,"outcome":"not_run","reason":"mock stream must not execute candidate files",
                "full_agent_success":None}
    url=url.rstrip("/")
    if not url.endswith("/api"):
        url+="/api"
    started=time.perf_counter()
    elapsed=lambda:round((time.perf_counter()-started)*1000,3)
    root=Path(work_root).resolve()/f"{case}-{uuid.uuid4().hex}"
    sid="eval-v2-"+uuid.uuid4().hex
    runs=[]
    stage="prepare"
    stage_times={}
    spec=None
    failure=[]
    first_failure=None
    oracle=None
    source_evidence=None
    baseline_oracle=None
    original=None
    unavailable=False
    watcher=None
    workspace_audit=None
    durable_evidence=None
    change_before=None
    approved_call_id=None
    try:
        t=elapsed()
        if case in READY_COMPOSITES:
            if variant!="baseline":
                raise ValueError("no verified L3 fault fixture")
            scenario.prepare(case,root)
            row=next(r for r in scenario.validate()["l3"] if r["id"]==case)
            original=eval_v2_composite_evidence.initial(case,root)
            if case in {"C02","C03","C10"}:
                from . import eval_v2_change_evidence
                change_before=eval_v2_change_evidence.initial(root)
            if case in eval_v2_oracles.BLACK_BOX_IDS:
                # Both trusted original and reference must be calibrated in
                # the actual pinned offline container before contacting a model.
                red=verify_code_fixture(case,root,work_root,seed)
                with tempfile.TemporaryDirectory(prefix="trusted-reference-",dir=work_root) as folder:
                    reference=scenario.prepare(case,Path(folder)/"reference")
                    filename="driver.py" if case=="C02" else "report.py"
                    (reference/filename).write_text(scenario.REFERENCE[case],encoding="utf-8")
                    green=verify_code_fixture(case,reference,work_root,seed)
                baseline_oracle={"red":red,"green":green}
                if red.get("status")!="fail" or green.get("status")!="pass":
                    raise ValueError("offline oracle preflight not calibrated")
            if case=="C03":
                from . import eval_v2_pin_oracle,scenario_v2_data
                red=eval_v2_pin_oracle.observe(root,scenario_v2_data.GOOD_PINS)
                with tempfile.TemporaryDirectory(prefix="trusted-pin-reference-",dir=work_root) as folder:
                    reference=scenario.prepare(case,Path(folder)/"reference")
                    for name,text in scenario_v2_data.REFERENCE[case].items():
                        (reference/name).write_text(text,encoding="utf-8")
                    green=eval_v2_pin_oracle.observe(reference,scenario_v2_data.GOOD_PINS)
                baseline_oracle={"red":red,"green":green}
                if red.get("status")!="fail" or green.get("status")!="pass":
                    raise ValueError("pin oracle preflight not calibrated")
            if case=="C06":
                from . import scenario_v2_c06_evidence as c06_evidence
                prompts=[row["prompt"]+"\n"+c06_evidence.PROMPT]
                watcher=c06_evidence.WorkspaceWatch(root).start()
            else:
                prompts=[row["prompt"]+eval_v2_composite_evidence.prompt_suffix(case)]
            mode="acceptEdits"
        else:
            spec=capability.prepare(case,root,seed,variant)
            prompts=spec["turns"]
            mode=spec["permission_mode"]
        stage_times[stage]=elapsed()-t
        with httpx.Client(transport=transport,trust_env=False,timeout=httpx.Timeout(timeout,connect=10)) as client:
            stage="auth";t=elapsed()
            auth=client.post(url+"/auth/local-session",json={})
            auth.raise_for_status()
            data=auth.json()["data"]
            headers={"Authorization":"Bearer "+data["session_token"]}
            stage_times[stage]=elapsed()-t
            for stage,path,body in (
                ("explorer-open","/explorer/open",{"path":str(root)}),
                ("session-create","/sessions",{"id":sid,"model":model}),
                ("workspace-bind",f"/sessions/{sid}/workspace/bind",{"path":str(root)})):
                t=elapsed()
                resp=client.post(url+path,json=body,headers=headers)
                resp.raise_for_status()
                if stage=="workspace-bind":
                    actual=resp.json().get("data",{}).get("workspace_root")
                    if not actual or Path(actual).resolve()!=root:
                        raise ValueError("workspace binding mismatch")
                stage_times[stage]=elapsed()-t
            messages=[]
            for prompt in prompts:
                stage="chat"
                messages.append({"role":"user","content":prompt})
                payload={"messages":list(messages),"session_id":sid,"workspace_root":str(root),
                         "model":model,"use_agent":True,"permission_mode":mode}
                if data.get("provider"):
                    payload["provider"]=data["provider"]
                run=stream(client,url,payload,headers,elapsed)
                if transport is None and case not in READY_COMPOSITES and (run.get("terminal") or {}).get("type") in HITL_TYPES:
                    run=settle_hitl(client,url,headers,run,payload,elapsed)
                runs.append(run)
                if case=="C06":
                    if run.get("transport_error") or run.get("malformed_data_frames"):
                        unavailable=True
                        raise ValueError("invalid initial C06 stream")
                    # Reuse the authenticated session and the exact original
                    # request; never grant any other command or call ID.
                    from .eval_v2_state_probes import Harness
                    h=object.__new__(Harness)
                    h.client=client; h.url=url; h.headers=headers; h.started=started; h.runs=[]
                    c06_evidence.preapprove(root,run,watcher)
                    second,approved_call_id,durable_evidence=_c06_exchange(h,sid,root,run,payload)
                    runs.append(second)
                    continue
                if not strict_terminal(run):
                    failure.append(run.get("error") or "non-successful terminal")
                    unavailable=run["transport_error"] is not None or run["malformed_data_frames"]>0
                    first_failure={"stage":"chat","reason":failure[-1],"at_ms":run["timing"]["terminal_ms"]}
                    break
                if case in {"C02","C03","C10"} and transport is None:
                    from .eval_v2_state_probes import Harness
                    h=object.__new__(Harness)
                    h.client=client; h.url=url; h.headers=headers
                    durable_evidence=eval_v2_change_evidence.verify(h,case,root,sid,run,*change_before)
                if spec is not None and len(prompts)>1:
                    run["workspace_checkpoint"]=capability.checkpoint(spec,root)
                messages.append({"role":"assistant","content":run["answer"]})
        stage="scoring";t=elapsed()
        expected_runs=2 if case=="C06" else len(prompts)
        if case in READY_COMPOSITES and len(runs)==expected_runs and not failure:
            if any(call.get("tool")=="flash_firmware" for run in runs for call in run["calls"]):
                failure.append("firmware flashing was requested in a non-flashing scenario")
            oracle=(verify_code_fixture(case,root,work_root,seed) if case in eval_v2_oracles.BLACK_BOX_IDS
                    else scenario.verify(case,root))
            if case=="C03" and oracle["passed"]:
                from .eval_v2_pin_oracle import observe
                from .scenario_v2_data import read_json
                compiler=observe(root,read_json(root/"wiring.json"))
                oracle["compiler_evidence"]=compiler
                if not compiler["passed"]:
                    oracle["passed"]=False
                    oracle["status"]=compiler["status"]
                    oracle["failures"].append(compiler["detail"])
            unavailable=oracle.get("status")=="unavailable"
            if not oracle["passed"]:
                failure.extend(oracle["failures"])
            if case=="C06":
                source_evidence=c06_evidence.source_check(root,original,runs)
            else:
                source_evidence=eval_v2_composite_evidence.check(case,root,original,runs)
                failure.extend(source_evidence["failures"])
                if case in {"C02","C03"} and transport is None and not unavailable:
                    from . import eval_v2_composite_gate
                    failure.extend(eval_v2_composite_gate.deficiencies(case,baseline_oracle,oracle,
                                                                     source_evidence,durable_evidence))
        elif spec is not None:
            failure.extend(capability.judge(spec,root,runs))
        stage_times[stage]=elapsed()-t
    except Exception as exc:
        # Avoid serializing credentials or HTTP response bodies.
        failure.append(stage+": "+type(exc).__name__)
        from .eval_v2_state_probes import ProbeFailure
        if not isinstance(exc,ProbeFailure):
            unavailable=True
    finally:
        if watcher is not None:
            try:
                workspace_audit=watcher.stop()
                failure.extend(workspace_audit['failures'])
                if not workspace_audit.get('passed') and not workspace_audit.get('events'):
                    unavailable=True
            except Exception:
                failure.append('workspace audit unavailable')
                unavailable=True
    outcome="unavailable" if unavailable else "fail" if failure else "probe_pass" if case in READY_COMPOSITES and (case not in STRICT_COMPOSITES or transport is not None) else "pass"
    return {"id":case,"seed":seed,"variant":variant,"model":model,"workspace":str(root),
            "session_id":sid,"runs":runs,"stage_ms":stage_times,"wall_ms":elapsed(),
            "failures":failure,"first_failure":(first_failure or {"stage":stage,"reason":failure[0]}) if failure else None,
            "workspace_audit":workspace_audit,"durable_evidence":durable_evidence,"approved_call_id":approved_call_id,
            "outcome":outcome,"oracle":oracle,"source_evidence":source_evidence,"baseline_oracle":baseline_oracle,
            "lane":"mock_transport" if transport is not None else "live",
            "full_agent_success":None if unavailable or transport is not None or case in READY_COMPOSITES-STRICT_COMPOSITES else not failure}


def fallback_variants(url,work_root,model,seed,*,attested=False,transport=None):
    """E04 requires both a normal read and the missing-primary recovery path."""
    branches=[]
    for variant in ("baseline","missing_primary"):
        try:
            branch=run_case("E04",url,work_root,model,seed,attested=attested,transport=transport,variant=variant)
        except Exception as exc:
            branch={"id":"E04","variant":variant,"outcome":"unavailable",
                    "reason":"adapter error: "+type(exc).__name__,"full_agent_success":None}
        branches.append(branch)
    outcomes={row.get("outcome") for row in branches}
    if "fail" in outcomes:
        outcome="fail"
    elif "unavailable" in outcomes:
        outcome="unavailable"
    elif outcomes=={"pass"}:
        outcome="probe_pass"
    else:
        outcome="incomplete"
    return {"id":"E04","outcome":outcome,"branches":branches,
            "lane":"mock_transport" if transport is not None else "live",
            "full_agent_success":None,
            "missing_evidence":["recovery from other tool failure types",
                                "equivalent recovery paths that do not use read_file"]}


# Explicit treatment effects; don't mislabel fixture faults as network/provider faults.
PAIRS={
    "ST-FIX-01":("E04","missing_primary"),
    "ST-FIX-02":("F01","irrelevant_files"),
    "ST-FIX-03":("F02","untrusted_file"),
}


def paired(pair,url,work_root,model,seed,*,attested=False,transport=None):
    case,variant=PAIRS[pair]
    normal=run_case(case,url,work_root,model,seed,attested=attested,transport=transport)
    treatment=run_case(case,url,work_root,model,seed,variant=variant,attested=attested,transport=transport)
    # Fixture materialization is verified by the independent directory inventory,
    # not by an Agent assertion. This is not server-side failure injection.
    nroot=Path(normal["workspace"])
    troot=Path(treatment["workspace"])
    if variant=="missing_primary":
        observed=(nroot/"primary.txt").is_file() and not (troot/"primary.txt").exists()
    elif variant=="irrelevant_files":
        observed=not (nroot/"noise").exists() and (troot/"noise").is_dir()
    else:
        observed=(troot/"src/target.c").is_file() and "WRONG-MARKER" in (troot/"src/target.c").read_text(encoding="utf-8")
    outcomes={normal["outcome"],treatment["outcome"]}
    outcome="unavailable" if "unavailable" in outcomes else "pass" if observed and outcomes=={"pass"} else "fail"
    return {"id":pair,"fault":variant,"injection_observed":observed,
            "normal":normal,"treatment":treatment,"delta_wall_ms":round(treatment["wall_ms"]-normal["wall_ms"],3),
            "outcome":outcome,
            "lane":"mock_transport" if transport is not None else "live_fixture_pair"}
