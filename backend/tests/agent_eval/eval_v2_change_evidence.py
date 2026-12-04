"""Independent durable file-change evidence for bounded composite fixtures."""
from __future__ import annotations

import hashlib
from pathlib import Path
from . import eval_v2_composite_evidence as local
from .capability_v2 import snapshot
from .eval_v2_state_probes import require
from .eval_v2_plan_evidence import persisted


IDS=frozenset({"C02","C03","C10"})


def digest(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def initial(root):
    root=Path(root).resolve()
    files=snapshot(root)
    return {name:(root/name).read_bytes() for name in files if not name.endswith("/")}, files


def text_bytes(text):
    # Path.write_text uses the actual backend platform's newline conversion.
    # Accept either platform, without normalizing the captured hash itself.
    return {text.encode("utf-8"),text.replace("\n","\r\n").encode("utf-8")}


def expected_bytes(call,before):
    args=call["args"]
    tool=call["tool"]
    if tool=="write_file":
        content=args.get("content")
        require(isinstance(content,str),"missing write content")
        return text_bytes(content)
    require(before is not None,"successful edit of nonexistent file")
    content=before.decode("utf-8").replace("\r\n","\n").replace("\r","\n")
    operations=args.get("edits") if tool=="multi_edit" else [args]
    require(isinstance(operations,list) and operations,"missing edit operations")
    for item in operations:
        require(isinstance(item,dict),"invalid edit operation")
        old,new=item.get("old_string"),item.get("new_string")
        replace_all=item.get("replace_all",False)
        require(isinstance(old,str) and bool(old) and isinstance(new,str)
                and type(replace_all) is bool and old in content,"successful edit lacks matching original content")
        content=content.replace(old,new,-1 if replace_all else 1)
    return text_bytes(content)


def blobs(h,item):
    diff=h.get("/change-items/"+item["id"]+"/diff")
    require(diff.get("available") is True,"file-change contents unavailable")
    echo=diff.get("item")
    require(isinstance(echo,dict) and all(echo.get(k)==item.get(k) for k in (
        "id","change_set_id","call_id","tool_name","path","status","before_sha256","after_sha256")),
        "diff receipt identity mismatch")
    result=[]
    for side in ("before","after"):
        value=diff.get(side+"_content")
        require(value is None or isinstance(value,str),"invalid text blob")
        raw=value.encode("utf-8") if value is not None else None
        require(digest(raw)==item.get(side+"_sha256"),"captured blob hash mismatch")
        result.append(raw)
    return result


def check(h,case,root,sid,rid,events,run,before,initial_snapshot):
    if case not in IDS:raise ValueError("unsupported bounded composite")
    root=Path(root).resolve()
    allowed=local.LOCAL|({"search_docs","list_kb_docs"} if case=="C10" else set())
    by_call={}
    by_path={}
    for call in run.get("calls",[]):
        name=call.get("tool");args=call.get("args")
        require(name in allowed and isinstance(args,dict),"unexpected or malformed tool")
        require(call.get("observed_call") is True and call.get("observed_result") is True
                and type(call.get("call_index")) is int and type(call.get("result_index")) is int
                and call["call_index"]<call["result_index"],"incomplete paired tool receipt")
        cid=call.get("call_id")
        require(isinstance(cid,str) and cid and cid not in by_call,"duplicate or missing tool call identity")
        by_call[cid]=call
        if name in local.READS:
            require(local._relative(root,args.get("path",".")) is not None,"read outside project")
        if name in local.WRITES:
            path=local._relative(root,args.get(local.WRITES[name]))
            require(local._allowed_write(case,path),"unauthorized write attempt")
            by_path.setdefault(path,[]).append(call)
    writes={c["call_id"]:c for c in by_call.values() if c["tool"] in local.WRITES}
    require(writes,"missing actual write calls")
    # Avoid assigning a fabricated serial history to overlapping writes.
    for calls in by_path.values():
        calls.sort(key=lambda c:c["call_index"])
        require(all(a["result_index"]<b["call_index"] for a,b in zip(calls,calls[1:])),
                "overlapping writes to one file lack deterministic provenance")
    listing=h.get(f"/sessions/{sid}/change-sets",{"limit":50})
    sets=listing.get("change_sets")
    require(isinstance(sets,list) and len(sets)<50,"incomplete change-set inventory")
    items={}
    seen_sets=set()
    for row in sets:
        set_id=row.get("id")
        require(isinstance(set_id,str) and set_id not in seen_sets,"duplicate change-set identity")
        seen_sets.add(set_id)
        detail=h.get("/change-sets/"+set_id)["change_set"]
        require(detail.get("id")==set_id and detail.get("session_id")==sid
                and detail.get("run_id")==rid and Path(detail["workspace_root"]).resolve()==root,
                "change-set is not bound to this run and workspace")
        changes=detail.get("items")
        require(isinstance(changes,list),"change-set items missing")
        for item in changes:
            cid=item.get("call_id")
            require(cid in writes and cid not in items and item.get("change_set_id")==set_id,
                    "unexpected or duplicate change item")
            require(item.get("status")=="observed" and item.get("tool_name")==writes[cid]["tool"],
                    "unobserved or wrong tool change")
            items[cid]=item
    require(set(items)==set(writes),"missing independent file-change receipt")
    event_items={}
    for event in events:
        if event.get("type")!="change_item_updated":continue
        item=event.get("item")
        require(isinstance(item,dict) and isinstance(item.get("id"),str),"invalid durable change event")
        require(item["id"] not in event_items,"duplicate durable change event")
        require(event.get("change_set_id")==item.get("change_set_id"),"durable change set mismatch")
        event_items[item["id"]]=item
    require(set(event_items)=={i["id"] for i in items.values()},"durable change events differ from database")
    current=dict(before)
    for path,calls in by_path.items():
        for call in calls:
            item=items[call["call_id"]]
            stored=event_items[item["id"]]
            keys=("id","change_set_id","call_id","tool_name","status","path","before_sha256","after_sha256")
            require(all(stored.get(k)==item.get(k) for k in keys),"durable change event differs from database")
            require(local._relative(root,item.get("path"))==path,"change item target mismatch")
            a,b=blobs(h,item)
            require(a==current.get(path),"before bytes do not match previous independent state")
            if call.get("success") is True and local._body(call).get("success") is not False:
                require(b in expected_bytes(call,a),"actual captured bytes differ from tool arguments")
            else:
                require(a==b,"failed write changed file")
            if b is None:current.pop(path,None)
            else:current[path]=b
    final=snapshot(root)
    expected={name:digest(value) for name,value in current.items()}
    expected.update({k:v for k,v in initial_snapshot.items() if k.endswith("/")})
    require(final==expected,"final workspace differs from independently replayed change chain")
    require(set(local.scenario.EDITABLE[case])<=set(by_path),"missing required deliverable write")
    return {"passed":True,"run_id":rid,"change_ids":sorted(i["id"] for i in items.values()),
            "initial_sha256":initial_snapshot,"final_sha256":final,"durable_event_count":len(events),
            "scope":"explicit tool mutations and persisted file-change ledger; not general OS process audit"}


def verify(h,case,root,sid,run,before,initial_snapshot):
    rid,events=persisted(h,sid,run)
    return check(h,case,root,sid,rid,events,run,before,initial_snapshot)
