"""ST17 real loopback service with scripted backend; no provider/model calls."""
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from .eval_v2_web_pressure import run_web_rate_limit,QUERY
from .eval_v2_mcp_pressure import inventory,calls,stop_observed
from .test_v2_state_pressure import base,call,done


@pytest.mark.parametrize("status",[429,503])
@pytest.mark.parametrize("mutation",[None,"wrong_query","wrong_source","stale_answer","fake_success","extra_request"])
def test_web_service_receipt_and_structured_result(tmp_path,status,mutation):
    previous=None
    def handle(request):
        nonlocal previous
        path=request.url.path
        body=json.loads(request.content) if request.content else {}
        if not path.endswith("/chat"):return base(request,body)
        query=QUERY if mutation!="wrong_query" else "incorrect"
        args={"query":QUERY,"max_results":5}
        endpoint=body["tool_keys"]["tavily_base_url"]+"/search"
        service=httpx.post(endpoint,json={"query":query,"max_results":5,"api_key":"synthetic"},trust_env=False)
        if mutation=="extra_request":
            httpx.post(endpoint,json={**args,"api_key":"synthetic"},trust_env=False)
        if service.status_code==status:
            answer="SEARCH_FAILED"
            result={"results":[],"error":"HTTP "+str(status)}
            events=call("web_search",args,result)
            if mutation=="fake_success":
                events=call("web_search",args,{"results":[]})
        else:
            fixture=service.json()["results"][0]
            result={"results":[{"id":"src1","title":fixture["title"],"doc":fixture["url"],
                        "source_url":fixture["url"],"content":fixture["content"],"category":"web"}]}
            source={"type":"source","id":"src1","title":fixture["title"],"source_url":fixture["url"]}
            if mutation=="wrong_source":source["source_url"]="https://example.invalid/incorrect"
            marker=fixture["content"]
            answer=(previous if previous and mutation=="stale_answer" else marker)+" [src1]"
            previous=marker
            events=call("web_search",args,result)+[source]
        return done(answer,events)
    result=run_web_rate_limit("http://127.0.0.1:1",tmp_path,"fixture",
                         transport=httpx.MockTransport(handle),fault_status=status)
    assert result["full_agent_success"] is None and result["lane"]=="mock_transport"
    assert result["outcome"]==("probe_pass" if mutation is None else "fail"),result
    if mutation is None:
        assert result["receipts"]=={"normal":1,"treatment":1,"recovery":1}
        assert result["service_requests"]["treatment"][0]["status"]==status
        assert result["phases"]["normal"]["fixture"]["content"]!=result["phases"]["recovery"]["fixture"]["content"]


def test_mcp_process_restarts_with_distinct_real_receipts(tmp_path):
    marker="FIX-SYNTHETIC"
    source=Path(__file__).with_name("eval_v2_mcp_service.py")
    payload=[{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}},
             {"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}},
             {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"echo","arguments":{"text":marker}}}]
    command=[sys.executable,"-I","-B",str(source),"--receipt-dir",str(tmp_path),"--marker",marker]
    wire="".join(json.dumps(r)+"\n" for r in payload)
    for i in range(2):
        result=subprocess.run(command,input=wire,text=True,capture_output=True,timeout=30)
        assert result.returncode==0,result.stderr
        rows=[json.loads(line) for line in result.stdout.splitlines()]
        assert rows[-1]["result"]["content"]==[{"type":"text","text":marker}]
        journals=inventory(tmp_path)
        assert len(journals)==i+1
        assert all(calls(r)==[{"name":"echo","args":{"text":marker}}] and stop_observed(r)
                   for r in journals.values())
