"""ST17 independent structured web response checks, separate from transport."""
from __future__ import annotations
from .eval_v2_state_probes import require


def verify_phase(run, receipt, expected, *, query, max_results, fault_status):
    """Bind one actual web request, tool result and answer to host-owned data."""
    require(receipt.get("query")==query and receipt.get("max_results")==max_results,
            "service request differs from the frozen task")
    require(receipt.get("status")==fault_status and receipt.get("response_written") is True,
            "independent service fault/response not observed")
    calls=run.get("calls",[])
    require(len(calls)==1,"unexpected tool count")
    call=calls[0]
    require(call.get("tool")=="web_search" and call.get("observed_call") is True
            and call.get("observed_result") is True and isinstance(call.get("call_id"),str)
            and bool(call["call_id"]) and type(call.get("call_index")) is int
            and type(call.get("result_index")) is int and call["call_index"]<call["result_index"],
            "incomplete paired search receipt")
    args=call.get("args")
    require(isinstance(args,dict) and args.get("query")==query
            and args.get("max_results",5)==max_results,"tool request does not match service request")
    raw=call.get("result")
    require(isinstance(raw,dict),"missing structured search result")
    data=raw.get("data")
    if isinstance(data,dict):raw={**raw,**data}
    rows=raw.get("results")
    require(isinstance(rows,list),"missing structured results list")
    sources=run.get("sources",[])
    if fault_status!=200:
        # The actual tool reports graceful degradation via an empty results
        # list plus a business error even when the outer envelope is successful.
        require(rows==[] and isinstance(raw.get("error"),str) and bool(raw["error"].strip())
                and run["answer"].strip()=="SEARCH_FAILED" and not sources,
                "fault was treated as success or emitted a fabricated source")
    else:
        require(call.get("success") is True and not raw.get("error") and len(rows)==1,
                "successful response not observed")
        row=rows[0]
        require(isinstance(row,dict) and row.get("title")==expected["title"]
                and row.get("source_url")==expected["url"] and row.get("doc")==expected["url"]
                and row.get("content")==expected["content"] and row.get("category")=="web",
                "tool result differs from independent response")
        sid=row.get("id")
        require(isinstance(sid,str) and sid.startswith("src") and sid[3:].isdigit(),"missing source identity")
        require(run["answer"].strip()==expected["content"]+" ["+sid+"]",
                "answer/citation differs from actual service response")
        matched=[r for r in sources if isinstance(r,dict) and r.get("id")==sid]
        require(len(sources)==len(matched)==1 and matched[0].get("title")==expected["title"],
                "emitted source differs from retrieved result")
        # Product source events carry source_url for web results.
        require(matched[0].get("source_url")==expected["url"],"emitted web URL differs from service")
    return True
