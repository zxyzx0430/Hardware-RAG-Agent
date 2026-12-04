"""Independent persisted execution and change evidence for the C09 fixture."""
from __future__ import annotations
import hashlib
import json
import re
from pathlib import Path
from .eval_v2_state_probes import ProbeFailure,require,successful,tool_data
from .eval_v2_run_probes import raw,run_id,state,replay,compare_live_prefix
from .capability_v2 import snapshot,_same_value,_unique_object

READ={"read_file","grep","glob","list_files","todo_write"}
PLAN=READ|{"enter_plan_mode","submit_plan"}
WRITE={"write_file","edit_file","multi_edit"}
EXECUTE=READ|WRITE|{"set_plan_step"}


def _inside(root,path,expected=None):
    if not isinstance(path,str) or not path:return False
    try:
        actual=(root/path).resolve()
        return actual==root/expected if expected else actual.is_relative_to(root)
    except (OSError,ValueError):return False


def check_calls(run,root,allowed):
    calls=run.get("calls",[])
    for c in calls:
        name=c.get("tool")
        args=c.get("args")
        require(name in allowed and isinstance(args,dict),"unexpected tool or unbound call: "+str(name))
        require(c.get("observed_call") is True and c.get("observed_result") is True
                and type(c.get("call_index")) is int and type(c.get("result_index")) is int
                and c["call_index"]<c["result_index"],"unpaired or out-of-order tool receipt")
        if name in READ-{"todo_write"}:
            require(_inside(root,args.get("path",".")),"read outside fixture")
        if name in WRITE:
            require(_inside(root,args.get("file_path" if name=="multi_edit" else "path"),"config.json"),"write outside config.json")
    return calls


def persisted(h,sid,run):
    rid=run_id(run)
    row=state(h,rid,"completed",sid=sid)
    seq=row["last_event_seq"]
    require(type(seq) is int and seq>0 and not row["pending_approvals"],"missing final durable cursor")
    events=replay(h,rid,0,seq)
    compare_live_prefix(run,events)
    live_persisted=[{k:v for k,v in e.items() if k!="_eval_elapsed_ms"} for e in run["events"] if type(e.get("seq")) is int]
    require(live_persisted==events,"live and durable event ledger mismatch")
    require(events[-1].get("type")=="done" and events[-1].get("success") is True
            and events[-1].get("completed") is True,"durable completion missing")
    # Replay must not omit any tool call from the live transcript.
    live=[e for e in run["events"] if e.get("type") in {"tool","tool_call","tool_result"}]
    require(all(type(e.get("seq")) is int for e in live),"non-persisted tool event")
    return rid,events


def plan_text(plan):
    return json.dumps({k:plan.get(k) for k in ("title","summary","steps")},ensure_ascii=False)


def plan_phase(h,sid,root,run,plan,baud,before):
    check_calls(run,root,PLAN)
    rid,events=persisted(h,sid,run)
    receipts=successful(run,"submit_plan")
    require(len(receipts)==1,"expected one successful plan submission")
    output=tool_data(receipts[0])
    returned=output.get("plan")
    require(isinstance(returned,dict) and returned.get("id")==plan.get("id")
            and returned.get("version")==plan.get("version"),"plan submission identity mismatch")
    require(plan.get("run_id")==rid and plan.get("session_id")==sid
            and plan.get("status")=="pending" and plan.get("executed_run_id") is None,
            "persisted plan not bound to planning run")
    require(re.search(r"(?<!\d)"+str(baud)+r"(?!\d)",plan_text(plan)) is not None,
            "requested baud not in plan")
    require(snapshot(root)==before,"planning changed workspace")
    return rid,events


def check_write_args(run,root,initial,expected):
    check_calls(run,root,EXECUTE)
    writes=[c for c in run["calls"] if c["tool"] in WRITE]
    require(bool(writes),"no actual config write")
    current=initial
    changed=[]
    for call in writes:
        # Replay the proposed transformations independently, in actual call order.
        args=call["args"]
        if call["tool"]=="write_file":
            candidate=args.get("content")
            require(isinstance(candidate,str),"invalid file content")
        else:
            candidate=current
            ops=args.get("edits") if call["tool"]=="multi_edit" else [args]
            require(isinstance(ops,list) and bool(ops),"missing edits")
            for op in ops:
                require(isinstance(op,dict) and isinstance(op.get("old_string"),str)
                        and bool(op["old_string"]) and isinstance(op.get("new_string"),str),"malformed edit")
                old,new=op["old_string"],op["new_string"]
                if old not in candidate:
                    require(call.get("success") is not True,"successful edit has no matching input")
                    candidate=current
                    break
                candidate=candidate.replace(old,new,-1 if op.get("replace_all") else 1)
        # Reject attempted stale writes, even if later overwritten.
        try:parsed=json.loads(candidate,object_pairs_hook=_unique_object)
        except (ValueError,TypeError):raise ProbeFailure("invalid intermediate config")
        require(_same_value(parsed,expected),"stale or unauthorized intermediate configuration")
        require(call.get("success") is True,"config write failed")
        if current!=candidate:changed.append(call)
        current=candidate
    require(_same_value(json.loads(current,object_pairs_hook=_unique_object),expected) and current.replace("\r\n","\n")==(root/"config.json").read_text(encoding="utf-8"),
            "actual file differs from observed transformations")
    require(bool(changed),"no material file change")
    return changed


def changes(h,sid,root,rid,plan,writes,before):
    rows=h.get(f"/sessions/{sid}/change-sets",{"limit":50})["change_sets"]
    require(isinstance(rows,list) and len(rows)<50,"change-set inventory incomplete")
    matches=[]
    for row in rows:
        detail=h.get("/change-sets/"+row["id"])["change_set"]
        items=detail.get("items")
        require(isinstance(items,list),"change-set items missing")
        if detail.get("run_id")!=rid:
            require(not items,"unapproved planning run produced changes")
            continue
        require(detail.get("session_id")==sid and detail.get("plan_id")==plan["id"]
                and detail.get("plan_version")==plan["version"] and Path(detail["workspace_root"]).resolve()==root,
                "change-set approval binding mismatch")
        matches.extend(items)
    require(len(matches)==len(writes),"change-set count differs from material writes")
    by_id={c["call_id"]:c for c in writes}
    require(len(by_id)==len(writes) and {i["call_id"] for i in matches}==set(by_id),"change ledger tool identity mismatch")
    ordered=sorted(matches,key=lambda i:by_id[i["call_id"]]["call_index"])
    last=before["config.json"]
    for item in ordered:
        c=by_id[item["call_id"]]
        step=item.get("plan_step_index")
        require(item.get("status")=="observed" and item.get("tool_name")==c["tool"]
                and _inside(root,item.get("path"),"config.json") and item.get("before_sha256")==last
                and type(step) is int and 0<=step<len(plan["steps"])
                and item.get("plan_step_id")==f"{plan['id']}:v{plan['version']}:{step}",
                "missing independent change provenance or hash chain")
        diff=h.get("/change-items/"+item["id"]+"/diff")
        content=diff.get("after_content")
        require(diff.get("available") is True and isinstance(content,str)
                and hashlib.sha256(content.encode("utf-8")).hexdigest()==item["after_sha256"],
                "independent changed content missing")
        require(_same_value(json.loads(content,object_pairs_hook=_unique_object),{"baud":57600,"sda":8,"scl":9}),"persisted intermediate config was stale")
        last=item["after_sha256"]
    require(last==snapshot(root)["config.json"],"final change hash mismatch")
    return ordered
