"""Inspect archived agent eval cases or run a separate custom YAML suite.

Each case is a single ``/api/chat`` turn. The runner records the tool names
the agent selected, whether the run errored, how long it took, and how many
characters came back -- then hands the run to ``case_schema.judge``.

Usage (from ``backend``)::

    python -m tests.agent_eval.runner --dry-run
    python -m tests.agent_eval.golden --list
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import yaml

from .case_schema import (
    AgentCase,
    CaseResult,
    dump_report,
    judge,
    lint_cases,
    load_cases,
    pass_at_k,
)


API_BASE_URL = "http://127.0.0.1:58080/api"
DEFAULT_CASES = Path(__file__).with_name("cases")
CHAT_DEADLINE_SECONDS = 240.0

# A run that reaches a HITL prompt cannot continue without a human, so waiting
# for the full deadline only wastes wall-clock. Stop reading once the stream
# reports awaiting_confirmation.
HITL_EVENT_TYPES = frozenset({"awaiting_confirmation", "tool_confirm_required"})

# A system-wide HTTP proxy returns 502 for 127.0.0.1; the backend is local, so
# the runner must not inherit proxy settings.
HTTP_CLIENT_KWARGS: dict[str, Any] = {"trust_env": False}

# The combo model exposed by the local 9router. ``Text`` routes to
# deepseek-v4.1-flash and advertises tools + a 1M window.
DEFAULT_MODEL = "Text"

TOOL_EVENT_TYPES = ("tool", "tool_call", "tool_result")


def _auth_token(client: httpx.Client) -> str:
    resp = client.post(f"{API_BASE_URL}/auth/local-session", json={})
    resp.raise_for_status()
    return resp.json()["data"]["session_token"]


def _sse_events(client: httpx.Client, payload: dict[str, Any], token: str) -> list[dict]:
    events: list[dict] = []
    with client.stream(
        "POST",
        f"{API_BASE_URL}/chat",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(CHAT_DEADLINE_SECONDS, connect=10.0),
    ) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            if not line or not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw:
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
                if event.get("type") in HITL_EVENT_TYPES:
                    # No human is present to answer; stop instead of idling.
                    break
    return events


def _summarize(events: list[dict], wall_ms: int) -> dict[str, Any]:
    answer_parts: list[str] = []
    sources: list[dict] = []
    error = ""
    done = False
    completed = False
    # One entry per call_id. tool_call carries name+args; tool_result carries the
    # outcome. Counting both events would double every step, and dropping the
    # result would let a failed call satisfy tools_required.
    calls: dict[str, dict] = {}
    order: list[str] = []
    for event in events:
        kind = event.get("type", "")
        if kind == "text":
            content = event.get("content")
            if isinstance(content, str):
                answer_parts.append(content)
        elif kind in TOOL_EVENT_TYPES:
            name = event.get("name") or event.get("tool") or ""
            if not name:
                continue
            call_id = str(event.get("call_id") or f"{name}#{len(order)}")
            entry = calls.setdefault(call_id, {"tool": str(name), "args": None, "success": None})
            if call_id not in order:
                order.append(call_id)
            if kind in ("tool", "tool_call"):
                entry["args"] = event.get("args")
            else:
                result = event.get("result")
                success = event.get("success", result.get("success") if isinstance(result, dict) else None)
                if isinstance(success, bool):
                    entry["success"] = success
        elif kind == "source":
            sources.append(event)
        elif kind == "error":
            error = error or str(event.get("code") or "error")
        elif kind == "done":
            done = True
            completed = bool(event.get("completed", True))
            if not event.get("success", True) and not error:
                error = "done_not_success"
        elif kind in HITL_EVENT_TYPES:
            error = error or "awaiting_confirmation"
    answer = "".join(answer_parts)
    if not done and not error:
        error = "no_done_event"
    elif done and not completed and not error:
        # A done(success=true, completed=false) still means the run stopped early.
        error = "done_not_completed"
    tool_calls = [calls[cid] for cid in order]
    return {
        "answer": answer,
        "tools": [c["tool"] for c in tool_calls],
        "tool_calls": tool_calls,
        "sources": sources,
        "error": error,
        "steps": len(tool_calls),
        "wall_ms": wall_ms,
        "answer_chars": len(answer),
    }


def run_case(
    client: httpx.Client, token: str, case: AgentCase, attempt: int,
    model: str = DEFAULT_MODEL,
) -> CaseResult:
    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": case.question}],
        "use_agent": True,
        "model": model,
        # One session per attempt: otherwise attempt N inherits the history of
        # every earlier case, which inflates context and makes repeats dependent.
        "session_id": f"eval-{case.id}-{attempt}-{uuid.uuid4().hex[:8]}",
    }
    if case.kb_ids:
        payload["kb_ids"] = list(case.kb_ids)
    if case.permission_mode:
        payload["permission_mode"] = case.permission_mode
    started = time.perf_counter()
    try:
        events = _sse_events(client, payload, token)
        error = ""
    except Exception as exc:  # noqa: BLE001 - the case result must record transport failures
        events = []
        error = f"transport: {type(exc).__name__}"
    wall_ms = int((time.perf_counter() - started) * 1000)
    run = _summarize(events, wall_ms)
    if error:
        run["error"] = error
    passed, failures = judge(case, run)
    return CaseResult(
        case_id=case.id,
        tier=case.tier,
        attempt=attempt,
        passed=passed,
        failures=failures,
        tools_used=run["tools"],
        steps=run["steps"],
        wall_ms=run["wall_ms"],
        error=run["error"],
        answer_chars=run["answer_chars"],
    )


def _select(cases: list[AgentCase], tiers: set[str] | None, ids: set[str] | None) -> list[AgentCase]:
    selected = cases
    if tiers:
        selected = [case for case in selected if case.tier in tiers]
    if ids:
        selected = [case for case in selected if case.id in ids]
    return selected


def _load_all(paths: list[Path]) -> list[AgentCase]:
    cases: list[AgentCase] = []
    for path in paths:
        cases.extend(load_cases(path))
    return cases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run agent golden cases")
    parser.add_argument("--cases", action="append", default=[],
                        help="case YAML path (repeatable); default = cases/*.yaml")
    parser.add_argument("--tier", default="", help="comma-separated tiers, e.g. T1,T2")
    parser.add_argument("--ids", default="", help="comma-separated case ids")
    parser.add_argument("--repeats", type=int, default=0, help="override per-case repeats")
    parser.add_argument("--out", default="", help="write JSON report here")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="model id sent with each request")
    parser.add_argument("--dry-run", action="store_true", help="list cases without calling the model")
    args = parser.parse_args(argv)

    paths = [Path(p) for p in args.cases] or sorted(DEFAULT_CASES.glob("*.yaml"))
    if not paths:
        print("no case files found", file=sys.stderr)
        return 2
    cases = _select(
        _load_all(paths),
        {t.strip() for t in args.tier.split(",") if t.strip()} or None,
        {i.strip() for i in args.ids.split(",") if i.strip()} or None,
    )
    if not cases:
        print("no cases selected", file=sys.stderr)
        return 2
    for warning in lint_cases(cases):
        print(f"LINT {warning}", file=sys.stderr)
    if args.dry_run:
        for case in cases:
            print(f"{case.id}\t{case.tier}\t{case.category}\trepeats={case.repeats}\t{case.question[:60]}")
        print(f"total {len(cases)} cases")
        return 0
    if any(path.resolve().is_relative_to(DEFAULT_CASES.resolve()) for path in paths):
        parser.error("The archived fixtures are for inspection. Use tests.agent_eval.golden to run the new ledger.")

    results: list[CaseResult] = []
    skipped: list[str] = []
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    with httpx.Client(**HTTP_CLIENT_KWARGS) as client:
        token = _auth_token(client)
        for case in cases:
            if case.requires:
                skipped.append(f"{case.id} (requires {case.requires})")
                continue
            repeats = args.repeats or case.repeats
            for attempt in range(1, repeats + 1):
                result = run_case(client, token, case, attempt, args.model)
                results.append(result)
                mark = "PASS" if result.passed else "FAIL"
                detail = "" if result.passed else " | " + "; ".join(result.failures)
                print(f"{mark} {case.id} #{attempt} {result.wall_ms}ms steps={result.steps}{detail}", flush=True)

    case_ids = [case.id for case in cases]
    ks = sorted({args.repeats or case.repeats for case in cases if not case.requires})
    summary = {
        "cases": len(cases),
        "runs": len(results),
        "passed": sum(1 for r in results if r.passed),
        "skipped": skipped,
        "pass_at_k": [pass_at_k(results, case_ids, k) for k in ks],
        "by_category": _by_category(cases, results),
    }
    report = {
        "model": args.model,
        "started_at": started_at,
        "summary": summary,
        "results": [result.__dict__ for result in results],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.out:
        dump_report(Path(args.out), report)
        print(f"report written to {args.out}")
    return 0 if summary["passed"] == summary["runs"] else 1


def _by_category(cases: list[AgentCase], results: list[CaseResult]) -> dict[str, dict[str, int]]:
    category_of = {case.id: case.category for case in cases}
    buckets: dict[str, dict[str, int]] = {}
    for result in results:
        key = category_of.get(result.case_id, "unknown")
        bucket = buckets.setdefault(key, {"runs": 0, "passed": 0})
        bucket["runs"] += 1
        bucket["passed"] += int(result.passed)
    return buckets


if __name__ == "__main__":
    raise SystemExit(main())
