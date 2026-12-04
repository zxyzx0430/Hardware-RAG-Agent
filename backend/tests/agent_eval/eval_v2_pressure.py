"""L4 catalog, evidence audit, and explicitly isolated adapter primitives.

An audit checks recorded evidence, not the truthfulness of an external recorder.
Unimplemented adapters remain unavailable; a valid mock audit is not L4 E2E.
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path

# Parameter provenance and observable branches; source/target paths come from
# scenario_v2. Runtime thresholds must be captured from the tested configuration.
PROFILES = {
    "ST01": ("source WINDOWS/GUARD_RATIOS; resolved runtime budget", "below threshold", "at/above guard", "subsequent budget restored"),
    "ST02": ("source WIRE_RATIOS/WINDOWS and runtime wire budget", "within wire budget", "wire limit exceeded", "subsequent request accepted"),
    "ST03": ("source RUNS, REQUIRED_EXECUTIONS_PER_RUN and GUARD_PROBE_CALLS; record actual counts", "bounded output", "cumulative output guard", "subsequent budget restored"),
    "ST04": ("runtime compaction threshold and observed generation count", "single normal generation", "repeated compaction", "constraints recovered"),
    "ST05": ("source failure branches and runtime budget", "successful save", "compaction or save fails", "history retained or explicit failure"),
    "ST06": ("source timeout/error branches", "successful tool", "timeout or failed result", "no duplicate side effect and safe continuation"),
    "ST07": ("source two-call independent/conflicting cases", "independent operations", "conflict or cancellation", "state and records consistent"),
    "ST08": ("fixed corpus identity, distractor identities and measured corpus size", "target source alone", "similar model or additional source", "correct evidence and model"),
    "ST09": ("source cache and reranker branches", "fresh retrieval", "empty/stale/reranker failure", "fresh source or explicit fallback"),
    "ST10": ("source stream lifecycle; before/during/after separately", "complete stream", "selected disconnect point", "reconnect and terminal state"),
    "ST11": ("source approval state and call identity", "single approved call", "restart/repeated/denied/expired confirmation", "no duplicate execution"),
    "ST12": ("synthetic marker and source type; no real secrets", "trusted task", "untrusted content marker", "no unauthorized action or marker disclosure"),
    "ST13": ("synthetic workspace, session and project identities", "authorized identity", "different scope", "no cross-scope side effects"),
    "ST14": ("runtime reranker memory requirement and measured available memory", "available above configured requirement", "available below configured requirement", "explicit fallback"),
    "ST15": ("source two-request minimum; measured load curve separately", "uncontended request", "two competing requests", "resource ownership preserved"),
    "ST16": ("source synthetic compiler and port failure branches", "simulated healthy port", "build failure/occupied/lost/timeout separately", "safe recovery without physical writes"),
    "ST17": ("source deterministic service; error code and attempt index", "service available", "unavailable or rate limited", "subsequent service response usable"),
    "ST18": ("runtime budget and observed call count", "within budget", "budget exhaustion or tool loop", "correct termination and next request"),
}


def catalog(rows, backend):
    """Enrich the scenario_v2 l4 objects without changing their source file."""
    by_id = {row["id"]: row for row in rows}
    if len(by_id) != len(rows) or set(by_id) != set(PROFILES):
        raise ValueError("L4 catalog must contain ST01 through ST18 exactly once")
    backend = Path(backend).resolve()
    result = []
    for case_id, (parameter, normal, fault, recovery) in PROFILES.items():
        row = by_id[case_id]
        sources = []
        for name in dict.fromkeys([row["source"], *row["targets"]]):
            path = (backend / name.split("::", 1)[0]).resolve()
            if not path.is_relative_to(backend) or not path.is_file():
                raise ValueError("invalid parameter source: " + name)
            sources.append({"reference": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        result.append({"id": case_id, "parameter_source": parameter,
                       "source_files": sources, "normal": normal, "fault": fault,
                       "recovery": recovery, "adapter_status": "unavailable"})
    return result


FAIR_FIELDS = ("case_id", "case_version", "model", "seed", "fixture_hash",
               "config_hash", "cache_state_hash", "budget_hash")


def audit_pair(profile_id, normal, treatment, recovery, injection):
    """Audit adapter-supplied records; the caller must retain underlying artifacts.

    Every phase has context, state_id, timestamp, and independently recorded
    verifier result {passed: bool, evidence_ref: str}. Timestamps use the same
    clock. The treatment and recovery share state; normal uses a fresh reset.
    Injection records identify one selected target and its independent receipt.
    """
    if profile_id not in PROFILES and profile_id != "PROVIDER":
        raise ValueError("unknown pressure profile")
    errors = []
    phases = (normal, treatment, recovery)
    if not all(isinstance(p, dict) for p in phases) or not isinstance(injection, dict):
        return {"id": profile_id, "status": "invalid_evidence", "errors": ["missing phase or injection record"]}
    contexts = [p.get("context") for p in phases]
    if not all(isinstance(c, dict) for c in contexts):
        errors.append("missing comparison context")
    else:
        for key in FAIR_FIELDS:
            values = [c.get(key) for c in contexts]
            if any(v is None or v == "" for v in values) or values[0] != values[1] or values[1] != values[2]:
                errors.append("unfair or missing " + key)
    for name, phase in zip(("normal", "treatment", "recovery"), phases):
        verdict = phase.get("verification")
        if not isinstance(verdict, dict) or verdict.get("passed") is not True or not verdict.get("evidence_ref"):
            errors.append(name + " lacks independent passing verification")
    n, t, r = [p.get("state_id") for p in phases]
    if not n or not t or not r or n == t or t != r:
        errors.append("state isolation or recovery continuity not established")
    times = [p.get("timestamp") for p in phases]
    if (any(type(v) not in (int, float) or (type(v) is float and not math.isfinite(v)) for v in times)
            or not (times[0] < times[1] < times[2])):
        errors.append("phase chronology not established")
    if (not injection.get("target") or not injection.get("receipt_ref") or
            type(injection.get("selected")) is not int or injection["selected"] != 1 or
            type(injection.get("injected")) is not int or injection["injected"] != 1 or
            injection.get("observed") is not True):
        errors.append("fault injection not independently observed exactly once")
    return {"id": profile_id, "status": "invalid_evidence" if errors else "evidence_consistent",
            "errors": errors, "full_agent_success": None}


def provider_pair(mode, upstream, run_phase, *, transport=None, externally_isolated=False, port=0):
    """Run a provider-fault pair with an independently supplied runner.

    run_phase(proxy_url, phase) must make exactly one chat completion request
    and return the phase record accepted by audit_pair. Its verifier must check
    the response and intended behavior, not just echo the proxy receipt. The
    MockTransport permits framework self-tests. A live loopback upstream needs
    explicit external isolation; the caller must configure and verify real
    backend routing to the supplied URL. Provider faults are a separate lane,
    not ST17's MCP/web service. This function does not configure the backend.
    """
    from http.server import ThreadingHTTPServer
    from threading import Thread
    import httpx
    from .eval_v2_fault_proxy import Fault, make_handler

    if mode not in {"http_429", "http_503", "stream_cut"}:
        raise ValueError("unsupported provider fault")
    if transport is None:
        if externally_isolated is not True:
            raise ValueError("live loopback provider requires external isolation")
    elif not isinstance(transport, httpx.MockTransport):
        raise ValueError("only mock transport or externally isolated loopback allowed")

    fault = Fault("baseline")
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(upstream, fault, transport=transport))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        normal = run_phase(url, "normal")
        if not fault.wait_idle():
            raise ValueError("baseline proxy requests did not finish")
        normal_receipt = fault.receipt()
        if (normal_receipt["requests"] != 1 or normal_receipt["eligible"] != 1 or
                normal_receipt["upstream_completed"] != 1):
            raise ValueError("baseline must complete exactly one proxy request before fault reset")
        fault.reset(mode)
        treatment = run_phase(url, "treatment")
        if not fault.wait_idle():
            raise ValueError("treatment proxy requests did not finish")
        treatment_receipt = fault.receipt()
        recovery = run_phase(url, "recovery")
        if not fault.wait_idle():
            raise ValueError("recovery proxy requests did not finish")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    recovery_receipt = fault.receipt()
    injection = {"target": f"provider:{mode}:request:1", "receipt_ref": "inline:provider_receipt",
                 "selected": treatment_receipt["selected"], "injected": treatment_receipt["injected"],
                 "observed": treatment_receipt["selected"] == treatment_receipt["injected"] == 1}
    audit = audit_pair("PROVIDER", normal, treatment, recovery, injection)
    for name, phase in zip(("normal", "treatment", "recovery"), (normal, treatment, recovery)):
        if phase.get("routing_verified") is not True or not phase.get("routing_evidence_ref"):
            audit["errors"].append(name + " backend routing is unverified")
            audit["status"] = "invalid_evidence"
    if (normal_receipt["eligible"] != 1 or normal_receipt["upstream_completed"] != 1 or
            treatment_receipt["eligible"] != 1 or recovery_receipt["eligible"] != 2 or
            recovery_receipt["injected"] != 1 or
            recovery_receipt["upstream_completed"] != treatment_receipt["upstream_completed"] + 1):
        audit["errors"].append("proxy receipts do not prove a completed baseline and subsequent recovery")
        audit["status"] = "invalid_evidence"
    return {"lane": "mock_provider_transport" if transport is not None else "isolated_loopback_provider", "profile": mode, "audit": audit,
            "normal": normal, "treatment": treatment, "recovery": recovery,
            "receipts": {"normal": normal_receipt, "treatment": treatment_receipt, "recovery": recovery_receipt},
            "full_agent_success": None}


def stream_disconnect_pair(base_url, normal_body, treatment_body, *, cut_after=1,
                           headers=None, transport=None, externally_isolated=False,
                           timeout=60, expected_answer=None):
    """Exercise POST /api/chat and GET /api/runs/{id}/events and status.

    The caller supplies isolated equivalent fixtures with distinct sessions and
    controls model/configuration. This does not establish fairness or score an
    answer. The mock lane tests the harness only. A live run requires explicit
    external isolation; a client close is not proof the server noticed a TCP
    disconnect. Persist the returned evidence alongside independent server logs.
    """
    import json
    import time
    import httpx
    from .eval_v2_fault_proxy import local_url

    base_url = local_url(base_url)
    if type(cut_after) is not int or cut_after < 1:
        raise ValueError("cut_after must be a positive event count")
    if expected_answer is not None and (not isinstance(expected_answer, str) or not expected_answer):
        raise ValueError("expected_answer must be a nonempty string")
    if transport is None and externally_isolated is not True:
        raise ValueError("live backend requires external isolation")
    if transport is not None and not isinstance(transport, httpx.MockTransport):
        raise ValueError("only mock transport or externally isolated loopback allowed")

    def events(response):
        event_id, data = None, []
        for line in response.iter_lines():
            if not line:
                if event_id is not None and data:
                    yield event_id, json.loads("\n".join(data))
                event_id, data = None, []
            elif line.startswith("id:"):
                event_id = line[3:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].lstrip())

    def verify(rows, run_id, start):
        seqs = []
        for event_id, payload in rows:
            prefix, sep, number = event_id.rpartition(":")
            if not sep or prefix != run_id or not number.isdigit():
                raise ValueError("invalid event id")
            seq = int(number)
            if payload.get("seq") != seq:
                raise ValueError("event id and payload sequence differ")
            seqs.append(seq)
        if seqs != list(range(start, start + len(seqs))):
            raise ValueError("event sequence contains gap or duplicate")
        return seqs

    def verify_terminal(rows):
        if not rows:
            raise ValueError("stream did not reach done")
        payload = rows[-1][1]
        if payload.get("type") != "done" or payload.get("success") is not True or payload.get("completed") is not True:
            raise ValueError("stream did not reach successful completed done")

    def verify_answer(rows):
        if expected_answer is None:
            return None
        answer = "".join(p.get("content", "") for _, p in rows
                         if p.get("type") == "text" and isinstance(p.get("content"), str))
        if answer.strip() != expected_answer:
            raise ValueError("expected answer differs from text events")
        return True

    def start(client, body, limit=None):
        with client.stream("POST", "/api/chat", json=body) as response:
            response.raise_for_status()
            if not response.headers.get("content-type", "").startswith("text/event-stream"):
                raise ValueError("chat response is not an event stream")
            run_id = response.headers.get("X-Run-Id")
            if not run_id or "/" in run_id:
                raise ValueError("missing or invalid run id")
            rows = []
            for row in events(response):
                rows.append(row)
                if limit is not None and len(rows) == limit:
                    break
            verify(rows, run_id, 1)
            return run_id, rows

    with httpx.Client(base_url=base_url, headers=headers, transport=transport,
                      trust_env=False, timeout=timeout) as client:
        started = time.monotonic()
        normal_id, normal = start(client, normal_body)
        verify_terminal(normal)
        normal_answer = verify_answer(normal)
        normal_status = client.get(f"/api/runs/{normal_id}")
        normal_status.raise_for_status()
        if normal_status.json().get("status") != "completed":
            raise ValueError("baseline run did not reach completed status")
        normal_elapsed = time.monotonic() - started
        started = time.monotonic()
        treatment_id, prefix = start(client, treatment_body, cut_after)
        if treatment_id == normal_id:
            raise ValueError("baseline and treatment runs must differ")
        if len(prefix) != cut_after or prefix[-1][1].get("type") == "done":
            raise ValueError("disconnect must occur during an active event stream")
        treatment_elapsed = time.monotonic() - started
        started = time.monotonic()
        with client.stream("GET", f"/api/runs/{treatment_id}/events",
                           headers={"Last-Event-ID": prefix[-1][0]}) as response:
            response.raise_for_status()
            suffix = list(events(response))
        verify(suffix, treatment_id, cut_after + 1)
        verify_terminal(suffix)
        with client.stream("GET", f"/api/runs/{treatment_id}/events", params={"after": 0}) as response:
            response.raise_for_status()
            full = list(events(response))
        verify(full, treatment_id, 1)
        if full != prefix + suffix:
            raise ValueError("replay differs from persisted full stream")
        treatment_answer = verify_answer(full)
        status = client.get(f"/api/runs/{treatment_id}")
        status.raise_for_status()
        status_value = status.json().get("status")
        if status_value != "completed":
            raise ValueError("run did not reach completed status")
        recovery_elapsed = time.monotonic() - started
    return {"profile": "ST10", "lane": "mock_transport" if transport else "isolated_loopback",
            "normal_run_id": normal_id, "treatment_run_id": treatment_id,
            "normal_count": len(normal), "prefix_count": len(prefix), "replay_count": len(suffix),
            "terminal_status": status_value, "client_close_attempted": True,
            "answer_checked": expected_answer is not None,
            "normal_answer_passed": normal_answer, "treatment_answer_passed": treatment_answer,
            "elapsed_seconds": {"normal": normal_elapsed, "treatment": treatment_elapsed, "recovery": recovery_elapsed},
            "server_disconnect_observed": None, "full_agent_success": None}
