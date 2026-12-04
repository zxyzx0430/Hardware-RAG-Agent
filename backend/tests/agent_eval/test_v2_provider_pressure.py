"""A simulated backend routes to the real local fault proxy."""
import json
import httpx

from .eval_v2_provider_pressure import run_provider_fault


def test_provider_route_and_fault_are_observed(tmp_path):
    def backend(request):
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        if path.endswith("/auth/local-session"):
            return httpx.Response(200, json={"data": {"session_token": "fixture"}})
        if path.endswith("/workspace/bind"):
            return httpx.Response(200, json={"data": {"workspace_root": body["path"]}})
        if path.endswith("/chat"):
            response = httpx.post(request.headers["x-base-url"] + "/chat/completions", json={}, trust_env=False)
            events = ([{"type": "error", "code": "provider_error"}, {"type": "done", "success": False, "completed": False}]
                      if response.status_code == 429 else
                      [{"type": "text", "content": "PINPROOF PROVIDER CHECK"}, {"type": "done", "success": True, "completed": True}])
            return httpx.Response(200, text="".join("data: " + json.dumps(x) + "\n\n" for x in events))
        return httpx.Response(200, json={"data": {}})
    provider = httpx.MockTransport(lambda request: httpx.Response(200, json={"choices": []}))
    result = run_provider_fault("http://127.0.0.1:1", tmp_path, "fixture", "http://127.0.0.1:2", "http_429",
                                backend_transport=httpx.MockTransport(backend), provider_transport=provider)
    assert result["outcome"] == "probe_pass", result
    assert result["probe"]["receipts"]["treatment"]["injected"] == 1
    assert result["full_agent_success"] is None
