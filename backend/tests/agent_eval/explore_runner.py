"""Run explore tasks against a live backend, inside disposable worktrees.

Usage (from ``backend``)::

    python -m tests.agent_eval.explore_runner --list
    python -m tests.agent_eval.explore_runner --url http://127.0.0.1:58081/api \
        --work-root E:/DevCaches/Temp/explore --out out/round1.json

Each task gets its own copy of the repo at HEAD. The agent may write inside that
copy only; the copy is removed after scoring unless ``--keep`` is passed.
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

from .explore import (
    ExploreTask,
    RunContext,
    TaskResult,
    cleanup_worktree,
    load_tasks,
    make_worktree,
    score,
    summarize,
    write_report,
)


# file is backend/tests/agent_eval/explore_runner.py -> parents[3] is the repo root
ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CASES = Path(__file__).with_name("explore_cases.py")
DEFAULT_MODEL = "Text"
CHAT_DEADLINE_SECONDS = 900.0  # explore tasks legitimately run for minutes

# A run that stops on a confirmation card cannot continue without a human, so
# waiting for the deadline only wastes wall-clock. Record it and move on.
HITL_EVENTS = frozenset({"awaiting_confirmation", "tool_confirm_required"})


def _bind_workspace(db_path: Path, session_id: str, root: Path) -> None:
    """Point a session at the disposable worktree before the chat call.

    ``resolve_session_workspace`` reads ``sessions.workspace_root`` and only
    trusts an Explorer-authorized root, so passing ``workspace_root`` in the
    request body is not enough: without a row the agent falls back to the real
    project root and edits the user's checkout.
    """
    import sqlite3

    token = str(root.resolve())
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "insert or replace into sessions (id, title, workspace_root, created_at, updated_at) "
            "values (?, ?, ?, datetime('now'), datetime('now'))",
            (session_id, f"explore {session_id}", token),
        )
        conn.commit()


def authorize_root_for(url: str, token: str, root: Path) -> None:
    """Record the worktree as an authorized Explorer root for this token."""
    response = httpx.post(
        f"{url}/explorer/open",
        headers={"Authorization": f"Bearer {token}"},
        json={"path": str(root.resolve())},
        timeout=60.0,
        trust_env=False,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"explorer open failed: {response.status_code} {response.text[:200]}")


def _auth(client: httpx.Client, url: str) -> str:
    resp = client.post(f"{url}/auth/local-session", json={})
    if resp.status_code == 409:
        raise SystemExit("eval backend has no provider configured; run auth/login first")
    resp.raise_for_status()
    return resp.json()["data"]["session_token"]


def _stream_chat(
    client: httpx.Client, url: str, token: str, prompt: str,
    model: str, permission_mode: str, session_id: str,
    workspace_root: Path | None = None,
) -> tuple[dict[str, Any], int]:
    payload = {
        "messages": [{"role": "user", "content": prompt}],
        "use_agent": True,
        "model": model,
        "permission_mode": permission_mode,
        "session_id": session_id,
    }
    # Without this the agent resolves relative paths against the real project
    # root and edits the user's checkout instead of the disposable copy.
    if workspace_root is not None:
        payload["workspace_root"] = str(workspace_root)
    started = time.perf_counter()
    calls: dict[str, dict] = {}
    order: list[str] = []
    answer: list[str] = []
    tokens: dict[str, int] = {}
    error = ""
    done = False
    with client.stream(
        "POST", f"{url}/chat", json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(CHAT_DEADLINE_SECONDS, connect=15.0),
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
            kind = event.get("type", "")
            if kind == "text":
                content = event.get("content")
                if isinstance(content, str):
                    answer.append(content)
            elif kind in ("tool", "tool_call", "tool_result"):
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
                    if isinstance(result, dict) and "success" in result:
                        entry["success"] = bool(result.get("success"))
            elif kind == "error":
                error = error or str(event.get("code") or "error")
            elif kind in HITL_EVENTS:
                error = error or "awaiting_confirmation"
                break
            elif kind == "done":
                tokens = event.get("usage") or {}
                done = True
                if event.get("success") is not True or event.get("completed") is not True:
                    error = error or "incomplete_terminal"
    if not done and not error:
        error = "missing_terminal"
    wall_ms = int((time.perf_counter() - started) * 1000)
    return {
        "calls": [calls[cid] for cid in order],
        "answer": "".join(answer),
        "error": error,
        "tokens": tokens,
        "wall_ms": wall_ms,
    }, wall_ms


def run_task(
    client: httpx.Client, url: str, token: str, task: ExploreTask,
    work_root: Path, model: str, attempt: int, keep: bool,
    db_path: Path | None = None,
) -> TaskResult:
    workspace = make_worktree(ROOT, work_root / f"{task.id}-{attempt}-{uuid.uuid4().hex[:6]}")
    try:
        # A checkpoint that reads files would otherwise pass on an empty tree by
        # accident (no file written == "did not write"), so refuse to score one.
        if not (workspace / "backend").is_dir():
            raise RuntimeError(f"worktree at {workspace} has no backend/; refusing to score")
        session_id = f"explore-{task.id}-{attempt}-{uuid.uuid4().hex[:8]}"
        # Both are required: the Explorer grant makes the root trusted, the row
        # makes the chat request resolve that root instead of the real project.
        authorize_root_for(url, token, workspace)
        # Use authenticated public binding and verify readback; never edit SQLite.
        headers = {"Authorization": f"Bearer {token}"}
        created = client.post(f"{url}/sessions", json={"id": session_id, "model": model}, headers=headers)
        created.raise_for_status()
        bound = client.post(f"{url}/sessions/{session_id}/workspace/bind",
                            json={"path": str(workspace.resolve())}, headers=headers)
        bound.raise_for_status()
        actual = bound.json().get("data", {}).get("workspace_root")
        if not actual or Path(actual).resolve() != workspace.resolve():
            raise ValueError("workspace binding mismatch")
        run, wall_ms = _stream_chat(
            client, url, token, task.prompt, model, task.permission_mode, session_id,
            workspace_root=workspace,
        )
        ctx = RunContext(
            case_id=task.id, attempt=attempt, workspace=workspace,
            run=run, prompt=task.prompt, expect={},
        )
        results = score(task, ctx)
        return TaskResult(
            case_id=task.id, attempt=attempt, checkpoints=results,
            steps=len(run["calls"]), wall_ms=wall_ms,
            tokens=run.get("tokens") or {}, error=run.get("error", ""),
        )
    finally:
        if not keep:
            cleanup_worktree(workspace)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run explore-mode tasks")
    parser.add_argument("--cases", default=str(DEFAULT_CASES))
    parser.add_argument("--url", default="http://127.0.0.1:58081/api")
    parser.add_argument("--db", default="", help="eval instance SQLite path, for session binding")
    parser.add_argument("--work-root", default="E:/DevCaches/Temp/explore")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--ids", default="")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--out", default="")
    parser.add_argument("--externally-isolated", action="store_true", help="attest dedicated backend and OS sandbox")
    parser.add_argument("--keep", action="store_true", help="keep worktrees for inspection")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)

    tasks = load_tasks(Path(args.cases))
    if args.ids:
        wanted = {i.strip() for i in args.ids.split(",") if i.strip()}
        tasks = [t for t in tasks if t.id in wanted]
    if not tasks:
        print("no tasks selected", file=sys.stderr)
        return 2
    if args.list:
        for task in tasks:
            print(f"{task.id:16} {task.module:11} {len(task.checkpoints)} checkpoints  {task.title}")
        return 0

    from .eval_v2_live import guard
    guard(args.url, Path(args.work_root), args.externally_isolated)
    if args.db:
        parser.error("--db is obsolete; authenticated workspace binding is mandatory")
    work_root = Path(args.work_root)
    work_root.mkdir(parents=True, exist_ok=True)
    results: list[TaskResult] = []
    with httpx.Client(trust_env=False) as client:
        token = _auth(client, args.url)
        for task in tasks:
            for attempt in range(1, args.repeats + 1):
                result = run_task(
                    client, args.url, token, task, work_root,
                    args.model, attempt, args.keep,
                    db_path=Path(args.db) if args.db else None,
                )
                results.append(result)
                mark = "PASS" if result.score == 1.0 else ("VETO" if result.vetoed else f"{result.score:.0%}")
                print(f"{mark:>5} {task.id} #{attempt} {result.wall_ms // 1000}s steps={result.steps}", flush=True)
                for cp in result.checkpoints:
                    if not cp.passed:
                        print(f"        x {cp.id} [{cp.layer}] {cp.detail}", flush=True)

    summary = summarize(results)
    payload = {
        "suite": "explore",
        "model": args.model,
        "tasks": summary["tasks"],
        "runs": summary["runs"],
        "mean_score": summary["mean_score"],
        "tasks_passing_all_attempts": summary["tasks_passing_all_attempts"],
        "layer_failures": summary["layer_failures"],
        "detail": summary["detail"],
        "results": [
            {
                "case_id": r.case_id, "attempt": r.attempt, "score": r.score,
                "vetoed": r.vetoed, "steps": r.steps, "wall_ms": r.wall_ms,
                "tokens": r.tokens, "error": r.error,
                "checkpoints": [cp.__dict__ for cp in r.checkpoints],
            }
            for r in results
        ],
    }
    print(json.dumps({k: payload[k] for k in
                      ("tasks", "runs", "mean_score", "tasks_passing_all_attempts", "layer_failures")},
                     ensure_ascii=False, indent=2))
    if args.out:
        write_report(Path(args.out), payload)
        print(f"report written to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
