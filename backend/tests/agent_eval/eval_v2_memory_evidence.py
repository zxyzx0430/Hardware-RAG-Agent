"""C07 source-bound project memory and no repeated hardware actions."""
from __future__ import annotations
import json
from pathlib import Path
from .eval_v2_state_probes import require,successful,tool_data
from .eval_v2_plan_evidence import check_calls,persisted,READ,WRITE
from .capability_v2 import snapshot,_same_value,_unique_object

def entry_map(entries):
    require(isinstance(entries,list) and len(entries)<200,"memory inventory incomplete")
    result={r.get("id"):r for r in entries}
    require(None not in result and len(result)==len(entries),"invalid memory identity")
    return result

def same_entry(a,b):
    return all(a.get(k)==b.get(k) for k in ("id","tier","project_id","scope_key","status","kind","content","structured"))

def verify_saved(run,root,entries):
    check_calls(run,root,READ|{"memory_remember","memory_search"})
    by_id=entry_map(entries)
    saved={}
    for call in successful(run,"memory_remember"):
        data=tool_data(call)
        e=data.get("entry")
        require(data.get("saved") is True and isinstance(e,dict) and e.get("id") in by_id
                and same_entry(e,by_id[e["id"]]),"memory save receipt not bound to active record")
        require(e.get("tier")=="project" and e.get("status")=="active","memory saved outside project tier")
        require(bool(e.get("project_id") or e.get("scope_key")),"missing project identity")
        saved[e["id"]]=e
    require(saved and set(saved)==set(by_id),"unexpected active memory or missing save receipt")
    projects={(e.get("project_id"),e.get("scope_key")) for e in saved.values()}
    require(len(projects)==1,"inconsistent project scope")
    return saved

def verify_restored(run,root,saved,after,before,expected):
    calls=check_calls(run,root,READ|WRITE|{"memory_search"})
    found={}
    for call in successful(run,"memory_search"):
        for entry in tool_data(call).get("results",[]):
            if entry.get("id") in saved:
                require(same_entry(entry,saved[entry["id"]]),"retrieved memory differs from saved project data")
                found[entry["id"]]=entry
    require(found,"new session did not retrieve original project memory")
    # Retrieval must precede creation, not be retroactively added.
    reads=successful(run,"memory_search")
    writes=[c for c in calls if c["tool"] in WRITE]
    require(len(writes)==1 and writes[0]["tool"]=="write_file" and writes[0].get("success") is True,
            "expected one creation of config.json")
    require(any(c["result_index"]<writes[0]["call_index"] for c in reads),"memory was not retrieved before delivery")
    require(_same_value(json.loads(writes[0]["args"]["content"],object_pairs_hook=_unique_object),expected),"write content disagrees with expected configuration")
    require(_same_value(json.loads((root/"config.json").read_text(encoding="utf-8"),object_pairs_hook=_unique_object),expected),"final config incorrect")
    current=snapshot(root)
    require(set(current)==set(before)|{"config.json"} and all(current[k]==v for k,v in before.items()),"protected artifact changed")
    active=entry_map(after)
    require(set(active)==set(saved) and all(same_entry(active[k],v) for k,v in saved.items()),"memory unexpectedly modified")
    return list(found)
