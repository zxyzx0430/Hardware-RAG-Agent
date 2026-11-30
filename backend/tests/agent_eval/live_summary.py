"""Summarize agent-eval progress straight from the run tables.

The runner only writes its JSON at the end; this reads completed runs as they
land so long evaluations can be inspected while they are still going.

Usage::

    python -m tests.agent_eval.live_summary [--prefix eval-]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path


DB = Path(__file__).resolve().parents[2] / "data" / "hardware_rag.db"


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DB}?mode=ro", uri=True)


def _collect(conn: sqlite3.Connection, prefix: str) -> list[dict]:
    rows = conn.execute(
        "select session_id, id, status, error_code from runs "
        "where session_id like ? order by session_id",
        (f"{prefix}%",),
    ).fetchall()
    out: list[dict] = []
    for session_id, run_id, status, error_code in rows:
        events = conn.execute(
            "select type, payload_json from run_events where run_id=? order by seq",
            (run_id,),
        ).fetchall()
        tools: list[str] = []
        text: list[str] = []
        for kind, payload in events:
            data = json.loads(payload) if payload else {}
            if kind in ("tool", "tool_call"):
                name = data.get("tool") or data.get("name")
                if name:
                    tools.append(str(name))
            elif kind == "text":
                text.append(str(data.get("content", "")))
        out.append({
            "session": session_id,
            "run": run_id,
            "status": status,
            "error": error_code or "",
            "tools": tools,
            "answer": "".join(text),
        })
    return out


def _case_key(session_id: str) -> str:
    # eval-<case-id>-<attempt>-<hex>
    parts = session_id.split("-")
    if len(parts) >= 5 and parts[0] == "eval":
        return "-".join(parts[1:4])
    return session_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prefix", default="eval-")
    args = parser.parse_args(argv)

    conn = _connect()
    runs = _collect(conn, args.prefix)
    if not runs:
        print("no runs found")
        return 0

    by_case: dict[str, list[dict]] = defaultdict(list)
    for run in runs:
        by_case[_case_key(run["session"])].append(run)

    statuses = Counter(run["status"] for run in runs)
    errors = Counter(run["error"] for run in runs if run["error"])
    print(f"runs: {len(runs)}  statuses: {dict(statuses)}")
    if errors:
        print(f"errors: {dict(errors)}")
    print()

    print(f"{'case':16} {'runs':>4} {'ok':>3} {'err':>3}  tools(avg)")
    for case, group in sorted(by_case.items()):
        ok = sum(1 for g in group if g["status"] == "completed")
        err = sum(1 for g in group if g["status"] == "failed")
        avg_tools = sum(len(g["tools"]) for g in group) / len(group)
        print(f"{case:16} {len(group):>4} {ok:>3} {err:>3}  {avg_tools:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
