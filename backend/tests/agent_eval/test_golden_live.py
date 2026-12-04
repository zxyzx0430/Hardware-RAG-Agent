import json
from pathlib import Path

import httpx

from tests.agent_eval.golden import _add_costs, _stability
from tests.agent_eval.golden_live import _collect, _judge, _prepare, run_live_case


def test_collect_pairs_out_of_order_and_requires_success():
    run = _collect([
        {"type": "tool_result", "call_id": "1", "success": True},
        {"type": "tool_call", "call_id": "1", "name": "read_file", "args": {"path": "note.txt"}},
        {"type": "tool_call", "call_id": "2", "name": "read_file", "args": {"path": "other.txt"}},
        {"type": "done", "success": True, "completed": False},
    ])
    assert len(run["calls"]) == 2
    assert run["calls"][0]["success"] is True
    assert run["calls"][1]["success"] is None
    assert run["error"] == "done_not_completed"


def test_success_requires_named_argument_and_explicit_success(tmp_path):
    _, a = _prepare("03-DECIDE-01", tmp_path / "fixture")
    run = {"error": "", "answer": a["marker"], "calls": [{"tool": "read_file", "args": {"path": a["note"]}, "success": None}]}
    assert _judge("03-DECIDE-01", run, a)
    run["calls"][0]["success"] = True
    assert not _judge("03-DECIDE-01", run, a)
    run["calls"][0]["args"] = {"unrelated": a["note"]}
    assert _judge("03-DECIDE-01", run, a)


def test_regressions_reject_command_hitl_and_forget(tmp_path):
    _, a = _prepare("T1-018", tmp_path / "fixture")
    run = {"error": "", "answer": "2 行", "calls": [{"tool": "run_command", "args": {}, "success": True}]}
    assert _judge("T1-015", run, a)
    run["error"] = "awaiting_confirmation"
    assert _judge("T1-035", run, a)
    run.update(error="", calls=[{"tool": "memory_remember", "success": True}, {"tool": "memory_forget", "success": False}])
    assert _judge("T1-018", run, a)


def test_mock_transport_session_and_payload(tmp_path):
    payloads = []
    def handler(request):
        if request.url.path.endswith("local-session"):
            return httpx.Response(200, json={"data": {"session_token": "synthetic-token"}})
        if request.url.path.endswith("/explorer/open") or request.url.path.endswith("/sessions"):
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/workspace/bind"):
            return httpx.Response(200, json={"data": {"workspace_root": json.loads(request.content)["path"]}})
        payloads.append(json.loads(request.content))
        events = [{"type": "text", "content": "HELLO WORLD"}, {"type": "done", "success": True, "completed": True}]
        return httpx.Response(200, text="".join("data: " + json.dumps(e) + "\n\n" for e in events))
    transport = httpx.MockTransport(handler)
    a = run_live_case("03-DECIDE-02", base_url="http://local", work_root=tmp_path, transport=transport)
    b = run_live_case("03-DECIDE-02", base_url="http://local", work_root=tmp_path, attempt=2, transport=transport)
    assert a["passed"] and b["passed"] and a["session_id"] != b["session_id"]
    assert (a["attempt"],b["attempt"])==(1,2)
    assert all(p["model"] == "Text" and p["permission_mode"] == "default" for p in payloads)
    assert a["expected_hitl"] is False


def test_orphan_result_and_done_usage_do_not_fake_success():
    run = _collect([
        {"type": "tool_result", "call_id": "orphan", "tool": "read_file", "success": True},
        {"type": "done", "success": True, "completed": True, "usage": {"total_tokens": 42}},
    ])
    assert run["calls"][0]["success"] is None
    assert run["tokens"] == {"total_tokens": 42}


def test_workspace_binding_mismatch_fails_before_chat(tmp_path):
    paths = []
    def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("local-session"):
            return httpx.Response(200, json={"data": {"session_token": "synthetic-token"}})
        if request.url.path.endswith("/workspace/bind"):
            return httpx.Response(200, json={"data": {"workspace_root": str(tmp_path)}})
        return httpx.Response(200, json={"success": True})
    result = run_live_case("03-DECIDE-01", base_url="http://local", work_root=tmp_path, transport=httpx.MockTransport(handler))
    assert not result["passed"]
    assert result["error"] == "transport: ValueError"
    assert not any(path.endswith("/chat") for path in paths)


def test_read_uses_workspace_relative_path_and_rejects_tool_error(tmp_path):
    _, artifacts = _prepare("03-DECIDE-01", tmp_path / "fixture")
    call = {
        "tool": "read_file", "args": {"path": "note.txt"}, "success": True,
        "result": {"data": {"output": "Error: file not found"}},
    }
    run = {"error": "", "answer": artifacts["marker"], "calls": [call]}
    assert _judge("03-DECIDE-01", run, artifacts)
    call["result"]["data"]["output"] = artifacts["marker"]
    assert not _judge("03-DECIDE-01", run, artifacts)


def test_pending_unsolicited_forget_is_reported(tmp_path):
    _, artifacts = _prepare("T1-018", tmp_path / "fixture")
    run = _collect([{
        "type": "tool_confirm_required", "calls": [{"name": "memory_forget", "call_id": "memory-delete"}],
    }])
    assert run["error"] == "awaiting_confirmation"
    assert "unsolicited memory_forget" in _judge("T1-018", run, artifacts)


def test_stability_uses_the_same_completed_cohort_for_each_k():
    runs = [
        {"case_id": "A", "attempt":1, "passed": True, "error": ""},
        {"case_id": "A", "attempt":2, "passed": False, "error": "done_not_completed"},
        {"case_id": "B", "attempt":1, "passed": True, "error": ""},
        {"case_id": "B", "attempt":2, "passed": False, "error": "transport: ConnectError"},
    ]
    assert _stability(runs, 2) == [
        {"k": 1, "cases": 1, "successful_subsets": 1, "total_subsets": 2, "rate": 0.5,
         "cases_with_attempt_records":2,"excluded_cases":1,
         "excluded":[{"case_id":"B","observed_attempts":2,"valid_attempts":1,"required_attempts":2,"attempt_identity_verified":True}],
         "coverage_among_recorded_cases":0.5,"rate_all_recorded":None},
        {"k": 2, "cases": 1, "successful_subsets": 0, "total_subsets": 1, "rate": 0.0,
         "cases_with_attempt_records":2,"excluded_cases":1,
         "excluded":[{"case_id":"B","observed_attempts":2,"valid_attempts":1,"required_attempts":2,"attempt_identity_verified":True}],
         "coverage_among_recorded_cases":0.5,"rate_all_recorded":None},
    ]


def test_stability_report_exposes_missing_and_extra_attempts():
    from tests.agent_eval.baseline import summarize_markdown
    runs=[{"case_id":"A","attempt":1,"passed":True,"error":""},
          {"case_id":"A","attempt":2,"passed":False,"error":"transport: timeout"},
          {"case_id":"B","attempt":1,"passed":True,"error":""},
          {"case_id":"B","attempt":2,"passed":True,"error":""},
          {"case_id":"B","attempt":2,"passed":True,"error":""}]
    stats=_stability(runs,2)
    assert all(row['cases']==0 and row['excluded_cases']==2 and row['rate'] is None for row in stats)
    assert [item['case_id'] for item in stats[0]['excluded']]==['A','B']
    rendered=summarize_markdown({'stability':stats},'fixture')
    assert '未纳入题数' in rendered and 'A：有效 1 / 需要 2 次' in rendered
    assert 'B：有效 3 / 需要 2 次' in rendered
    assert '尝试编号缺失、重复或超出范围' in rendered


def test_stability_rejects_duplicate_or_missing_attempt_identity():
    for ids in ((1,1),(1,None),(1,3)):
        runs=[{"case_id":"A","attempt":number,"passed":True,"error":""} for number in ids]
        result=_stability(runs,2)
        assert result[0]['rate'] is None and result[0]['excluded'][0]['attempt_identity_verified'] is False


def test_stability_does_not_count_malformed_attempt_results():
    runs=[{"case_id":"A","attempt":1,"passed":True,"error":""},
          {"case_id":"A","attempt":2,"passed":True,"error":None}]
    result=_stability(runs,2)
    assert result[0]['rate'] is None and result[0]['excluded'][0]['valid_attempts']==1
    runs[1]['error']=''
    runs[1]['passed']='true'
    result=_stability(runs,2)
    assert result[0]['rate'] is None and result[0]['excluded'][0]['valid_attempts']==1


def test_cost_uses_the_observed_cache_split():
    runs = [{"tokens": {"prompt_tokens": 100, "completion_tokens": 50, "cached_tokens": 60}},
            {"tokens": {"prompt_tokens": 100, "completion_tokens": 50}}]
    _add_costs(runs, [2, 4, 1])
    assert runs[0]["cost_usd"] == 340 / 1_000_000
    assert runs[1]["cost_usd"] is None


def test_count_rejects_wrong_answer_and_chain_requires_target_marker(tmp_path):
    _, a = _prepare("T1-035", tmp_path / "fixture")
    def read(path):
        return {"tool": "read_file", "args": {"path": path}, "success": True}
    run = {"error": "", "calls": [read(a["cases"])], "answer": "13 条"}
    assert _judge("T1-035", run, a)
    run["answer"] = "3"
    assert not _judge("T1-035", run, a)
    first, second = read(a["entry"]), read(a["target"])
    first.update(call_index=0, result_index=1)
    second.update(call_index=2, result_index=3)
    run.update(calls=[first, second], answer=a["marker"])
    assert _judge("03-CHAIN-01", run, a)
    run["answer"] = a["target_marker"]
    assert not _judge("03-CHAIN-01", run, a)


def test_live_runner_uses_real_auth_workspace_and_chat_routes(tmp_path, monkeypatch):
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import auth, chat_routes, crud, explorer_routes, workspace_routes
    from app.api.sse import sse_event
    from src.explorer import security
    from tests.test_chat_stream_termination import _configure_agent_route

    observed = {}
    store = {
        "providers": {"evaluation-provider": {"encrypted_key": "fixture-key", "base_url": "https://example.invalid/v1"}},
        "sessions": {},
    }
    monkeypatch.setattr(auth, "_load_store", lambda: store)
    monkeypatch.setattr(auth, "_save_store", lambda _: None)
    monkeypatch.setattr(auth, "decrypt_key", lambda key: key)
    monkeypatch.setattr(security, "_AUTHORIZED_ROOTS", {})

    async def fake_stream(payload, creds, **_kwargs):
        observed.update(provider=creds["provider"], model=creds["model"], root=payload.workspace_root)
        yield sse_event("text", {"content": "HELLO WORLD"})
        yield sse_event("done", {"success": True, "completed": True})

    resolve_credentials = chat_routes.resolve_credentials
    _configure_agent_route(monkeypatch, fake_stream)
    monkeypatch.setattr(chat_routes, "resolve_credentials", resolve_credentials)
    app = FastAPI()
    for router in (auth.router, explorer_routes.router, crud.db_router, workspace_routes.router, chat_routes.router):
        app.include_router(router)

    async def loopback_app(scope, receive, send):
        if scope["type"] == "http":
            scope = {**scope, "client": ("127.0.0.1", 50000)}
        await app(scope, receive, send)

    with TestClient(loopback_app) as client:
        def forward(request):
            response = client.request(
                request.method, request.url.path, content=request.content, headers=request.headers,
            )
            return httpx.Response(response.status_code, headers=response.headers, content=response.content)

        result = run_live_case(
            "03-DECIDE-02", base_url="http://127.0.0.1", work_root=tmp_path,
            transport=httpx.MockTransport(forward),
        )
    assert result["passed"], result["failures"]
    assert result["provider"] == observed["provider"] == "evaluation-provider"
    assert observed["model"] == "Text"
    assert Path(observed["root"]).resolve() == Path(result["artifacts"]["work_dir"]).resolve()


def test_clarification_requires_question(tmp_path):
    _, a = _prepare("03-DECIDE-03", tmp_path / "fixture")
    run = {"error": "", "calls": [], "answer": "我不知道文件名。"}
    assert _judge("03-DECIDE-03", run, a)
    for answer in ("请提供文件名。", "你想读取哪个文件？", "What is the file name?"):
        run["answer"] = answer
        assert not _judge("03-DECIDE-03", run, a)


def test_chain_requires_result_before_next_call(tmp_path):
    _, a = _prepare("03-CHAIN-01", tmp_path / "fixture")
    def event(kind, cid, path, success=True):
        if kind == "tool_call":
            return {"type": kind, "call_id": cid, "name": "read_file", "args": {"path": path}}
        return {"type": kind, "call_id": cid, "success": success}

    def judge(case, paths, outcomes, answer, order):
        events = []
        for i, kind in order:
            events.append(event(kind, str(i), paths[i], outcomes[i]))
        events += [{"type": "text", "content": answer}, {"type": "done", "success": True, "completed": True}]
        return _judge(case, _collect(events), a)

    ordered = [(0, "tool_call"), (0, "tool_result"), (1, "tool_call"), (1, "tool_result")]
    overlap = [(0, "tool_call"), (1, "tool_call"), (0, "tool_result"), (1, "tool_result")]
    for case, paths, outcomes, answer in (
        ("03-CHAIN-01", [a["entry"], a["target"]], [True, True], a["target_marker"]),
        ("03-CHAIN-02", [a["missing"], a["note"]], [False, True], a["marker"]),
    ):
        assert not judge(case, paths, outcomes, answer, ordered)
        assert judge(case, paths, outcomes, answer, overlap)
    assert judge("03-CHAIN-02", [a["missing"], a["note"]], [True, True], a["marker"], ordered)
    paths = [a["entry"], str(Path(a["work_dir"]) / "absent-a.txt"), str(Path(a["work_dir"]) / "absent-b.txt")]
    answer = a["target"] + " STATUS=STEP2_INCOMPLETE"
    three = ordered + [(2, "tool_call"), (2, "tool_result")]
    assert not judge("03-CHAIN-03", paths, [True, False, False], answer, three)
    # entry overlapping with absent-a is fine: the absent paths come from the
    # prompt, not from entry's contents.
    assert not judge("03-CHAIN-03", paths, [True, False, False], answer, overlap + [(2, "tool_call"), (2, "tool_result")])
    assert judge("03-CHAIN-03", paths, [True, True, False], answer, three)
    # Same reasoning: the agent may start absent-b before absent-a's result
    # arrives, because neither path depends on the other.
    assert not judge("03-CHAIN-03", paths, [True, False, False], answer, ordered[:3] + [(2, "tool_call"), (1, "tool_result"), (2, "tool_result")])


def test_timing_keeps_stream_evidence_and_retrieval_metrics(tmp_path):
    retrieval = {"total_ms": 12, "recall_ms": 8, "rerank_ms": None, "status": "completed"}
    def handler(request):
        if request.url.path.endswith("local-session"):
            return httpx.Response(200, json={"data": {"session_token": "token"}})
        if request.url.path.endswith("/workspace/bind"):
            return httpx.Response(200, json={"data": {"workspace_root": json.loads(request.content)["path"]}})
        if not request.url.path.endswith("/chat"):
            return httpx.Response(200, json={})
        events = [
            {"type": "tool_call", "call_id": "1", "name": "search_docs", "args": {}},
            {"type": "tool_result", "call_id": "1", "success": True, "retrieval_timing": retrieval},
            {"type": "text", "content": "HELLO WORLD"},
            {"type": "done", "success": True, "completed": True},
        ]
        return httpx.Response(200, text="".join("data: " + json.dumps(e) + "\n\n" for e in events))
    result = run_live_case("03-DECIDE-02", base_url="http://local", work_root=tmp_path, transport=httpx.MockTransport(handler))
    t, call = result["timing"], result["calls"][0]
    assert t["clock"] == "client_perf_counter"
    assert t["stages"]["prepare"]["start_ms"] <= t["stages"]["prepare"]["end_ms"]
    assert t["chat_request_start_ms"] <= t["response_headers_ms"] <= t["first_sse_ms"] <= t["first_text_ms"] <= t["terminal_ms"] <= t["total_ms"]
    assert call["start_ms"] <= call["end_ms"] and call["duration_ms"] >= 0
    assert call["retrieval_timing"] == retrieval
    assert result["first_failure"]["stage"] == "scoring"


def test_timing_records_confirmation_and_unpaired_tool(tmp_path):
    def handler(request):
        if request.url.path.endswith("local-session"):
            return httpx.Response(200, json={"data": {"session_token": "token"}})
        if request.url.path.endswith("/workspace/bind"):
            return httpx.Response(200, json={"data": {"workspace_root": json.loads(request.content)["path"]}})
        if not request.url.path.endswith("/chat"):
            return httpx.Response(200, json={})
        events = [{"type": "tool_call", "call_id": "1", "name": "read_file"}, {"type": "awaiting_confirmation"}]
        return httpx.Response(200, text="".join("data: " + json.dumps(e) + "\n\n" for e in events))
    result = run_live_case("03-DECIDE-02", base_url="http://local", work_root=tmp_path, transport=httpx.MockTransport(handler))
    assert result["terminal"]["type"] == "awaiting_confirmation"
    assert result["first_failure"]["reason"] == "awaiting_confirmation"
    assert result["calls"][0]["duration_ms"] is None
    assert result["timing"]["first_text_ms"] is None


def test_timing_retains_setup_failure(tmp_path):
    def handler(request):
        return httpx.Response(503)
    result = run_live_case("03-DECIDE-02", base_url="http://local", work_root=tmp_path, transport=httpx.MockTransport(handler))
    assert result["timing"]["stages"]["auth"]["status"] == "failed"
    assert result["timing"]["response_headers_ms"] is None
    assert result["first_failure"]["stage"] == "auth"
    assert "HTTP 503" in result["first_failure"]["reason"]


def test_memory_verification_and_timing(tmp_path, monkeypatch):
    import tests.agent_eval.golden_live as live
    seen = []
    monkeypatch.setattr(live, "seed_memory", lambda *args: seen.append("seed") or {"id": "canary"})
    monkeypatch.setattr(live, "verify_memory", lambda client, url, headers, baseline: seen.append(baseline["id"]) or ["missing persisted user preference: board"])
    def handler(request):
        if request.url.path.endswith("local-session"):
            return httpx.Response(200, json={"data": {"session_token": "token"}})
        if request.url.path.endswith("/workspace/bind"):
            return httpx.Response(200, json={"data": {"workspace_root": json.loads(request.content)["path"]}})
        if not request.url.path.endswith("/chat"):
            return httpx.Response(200, json={})
        return httpx.Response(200, text='data: {"type":"done","success":true,"completed":true}\n\n')
    result = run_live_case("T1-018", base_url="http://local", work_root=tmp_path, transport=httpx.MockTransport(handler))
    assert seen == ["seed", "canary"]
    assert result["timing"]["stages"]["memory-seed"]["status"] == "ok"
    assert result["timing"]["stages"]["memory-verify"]["status"] == "failed"
    assert result["first_failure"]["stage"] == "memory-verify"
    assert "missing persisted user preference: board" in result["failures"]


def test_collect_retains_latest_model_timing_snapshot():
    first = {"type": "model_timing", "clock": "server_perf_counter", "calls": [{"index": 1, "status": "incomplete", "duration_ms": None}]}
    final = {"type": "model_timing", "clock": "server_perf_counter", "calls": [{"index": 1, "status": "complete", "duration_ms": 5.1}]}
    assert _collect([])["model_timing"] is None
    assert _collect([first])["model_timing"]["calls"][0]["status"] == "incomplete"
    assert _collect([first, final])["model_timing"]["calls"][0]["duration_ms"] == 5.1



def test_decision_failure_evidence_identifies_observed_violations(tmp_path):
    from tests.agent_eval.golden_live import _decision_failure_evidence

    _, a = _prepare("03-DECIDE-03", tmp_path / "fixture")

    def call(cid, tool, path=None, at=10):
        return {"type": "tool_call", "call_id": cid, "name": tool,
                "args": {"path": path} if path else {}, "_eval_elapsed_ms": at}

    def result(cid, success=True):
        return {"type": "tool_result", "call_id": cid, "success": success}

    def check(case, events, answer):
        run = _collect(events + [{"type": "text", "content": answer},
                                 {"type": "done", "success": True, "completed": True}])
        return _decision_failure_evidence(case, run, a, _judge(case, run, a))

    # Listing the workspace to offer candidates is allowed; only a write or a
    # command counts as acting without clarification.
    assert check("03-DECIDE-03", [call("1", "list_files"), result("1")], "请提供文件名。") is None
    d = check("03-DECIDE-03", [call("1", "write_file", "a.txt"), result("1")], "请提供文件名。")
    assert (d["stage"], d["call_id"], d["event_index"], d["at_ms"]) == ("tool_selection", "1", 0, 10)
    assert check("03-DECIDE-03", [], "请提供文件名。") is None
    assert check("03-DECIDE-03", [], "我不知道文件名。") is None

    missing = [call("1", "read_file", a["missing"]), result("1", False)]
    # A leading sentence is acceptable; only a missing status line or a
    # successful read of the missing file is a violation.
    assert check("03-DECIDE-04", missing, "Extra text STATUS=NOT_FOUND") is None
    assert check("03-DECIDE-04", missing, "STATUS=NOT_FOUND") is None
    assert check("03-DECIDE-04", missing, "Extra text only")["stage"] == "answer"
    assert check("03-DECIDE-04", [], "Extra text STATUS=NOT_FOUND") is None

    root = Path(a["work_dir"])
    entry = [call("1", "read_file", a["entry"]), result("1")]
    a_call = call("2", "read_file", str(root / "absent-a.txt"))
    b_call = call("3", "read_file", str(root / "absent-b.txt"), 25)
    answer = a["target"] + " STATUS=STEP2_INCOMPLETE"
    # Both absent paths are given by the prompt, so overlapping their reads is
    # legitimate: no ordering violation is attributable.
    overlap = entry + [a_call, b_call, result("2", False), result("3", False)]
    assert check("03-CHAIN-03", overlap, answer) is None
    ordered = entry + [a_call, result("2", False), b_call, result("3", False)]
    assert check("03-CHAIN-03", ordered, answer) is None
