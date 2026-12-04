"""Optional isolated Agent-to-provider fault probe; separate from ST17 web."""
from __future__ import annotations

import time
import uuid
from pathlib import Path

import httpx

from .eval_v2_pressure import FAIR_FIELDS, provider_pair


def run_provider_fault(url, work_root, model, upstream, mode, *, attested=False,
                       backend_transport=None, provider_transport=None, timeout=120):
    """Route request-scoped OpenAI base URL via the local fault proxy.

    A disposable isolated backend and local upstream are required.  Treatment
    must visibly fail, and recovery reuses its session. Proxy counters verify
    that a completion reached the selected route. Retries can invalidate the
    one-request experiment. This probe does not claim complete L4 coverage.
    """
    from .eval_v2_live import guard, stream, strict_terminal

    if backend_transport is None:
        guard(url, work_root, attested)
    elif not isinstance(backend_transport, httpx.MockTransport):
        raise ValueError("backend transport must be mock or isolated loopback")
    base = url.rstrip("/").removesuffix("/api") + "/api"
    root = Path(work_root).resolve() / ("provider-" + uuid.uuid4().hex)
    root.mkdir()
    start = time.perf_counter()
    elapsed = lambda: round((time.perf_counter() - start) * 1000, 3)
    sessions = {}
    runs = {}
    with httpx.Client(transport=backend_transport, trust_env=False, timeout=timeout) as client:
        auth = client.post(base + "/auth/local-session", json={})
        auth.raise_for_status()
        token = auth.json()["data"]["session_token"]
        def phase(proxy_url, name):
            headers = {"Authorization": "Bearer " + token,
                       "x-base-url": proxy_url + "/v1", "x-api-key": "synthetic"}
            if name != "recovery":
                workspace = root / name
                workspace.mkdir()
                session = "eval-provider-" + uuid.uuid4().hex
                for path, body in (("/explorer/open", {"path": str(workspace)}),
                                   ("/sessions", {"id": session, "model": model}),
                                   (f"/sessions/{session}/workspace/bind", {"path": str(workspace)})):
                    response = client.post(base + path, json=body, headers=headers)
                    response.raise_for_status()
                if Path(response.json()["data"]["workspace_root"]).resolve() != workspace:
                    raise ValueError("workspace binding mismatch")
                sessions[name] = (session, workspace)
            session, workspace = sessions["treatment" if name == "recovery" else name]
            payload = {"messages": [{"role": "user", "content": "Return only this exact text: PINPROOF PROVIDER CHECK"}],
                       "session_id": session, "workspace_root": str(workspace), "model": model,
                       "provider": "openai", "use_agent": True, "permission_mode": "plan"}
            run = stream(client, base, payload, headers, elapsed)
            runs[name] = run
            passed = (not strict_terminal(run) and bool(run.get("error")) if name == "treatment"
                      else strict_terminal(run) and run.get("answer", "").strip() == "PINPROOF PROVIDER CHECK")
            context = {key: "probe-unverified" for key in FAIR_FIELDS}
            context.update(case_id="provider", model=model)
            return {"context": context, "state_id": "normal" if name == "normal" else "treatment",
                    "timestamp": time.monotonic(), "verification": {"passed": passed, "evidence_ref": "inline:" + name},
                    "routing_verified": True, "routing_evidence_ref": "inline:proxy_receipt"}
        try:
            result = provider_pair(mode, upstream, phase, transport=provider_transport,
                                   externally_isolated=attested)
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            return {"outcome": "unavailable", "reason": type(exc).__name__, "runs": runs,
                    "full_agent_success": None}
    # Context hashes and separate resource evidence are not independently
    # verified. A consistent proxy receipt is a probe, not formal success.
    return {"outcome": "probe_pass" if result["audit"]["status"] == "evidence_consistent" else "incomplete",
            "probe": result, "runs": runs, "full_agent_success": None,
            "reason": "Provider fault probe only; independent fairness and resource evidence missing."}
