"""M03 project and session isolation through real sessions and memory API.

The caller provides a dedicated isolated backend. Mock transport is self-test
only. Exact synthetic values and IDs are checked against product API readback.
"""
from __future__ import annotations
import json
import random
import time
import uuid
from pathlib import Path
import httpx

from .capability_v2 import snapshot
from .eval_v2_live import guard
from .eval_v2_state_probes import Harness, ProbeFailure, finish, preserve, records, require, successful, tool_data
from .scenario_v2_stateful import bind

IDS = STRICT_IDS = MEMORY_IDS = frozenset({"M03"})


def exercise(h, seed):
    from app.db.project_identity import current_project_id
    rng = random.Random(seed)
    namespace = "EVALSCOPE" + uuid.uuid4().hex
    values = ["FIX-" + f"{rng.getrandbits(80):020X}" for _ in range(4)]
    before = records(h)
    sa, ra = h.session("project-A")
    sb, rb = h.session("project-B")
    sa2 = bind(h.client, h.url, h.headers, ra.resolve(), h.model)
    sb2 = bind(h.client, h.url, h.headers, rb.resolve(), h.model)
    require(len({sa, sa2, sb, sb2}) == 4, "sessions must be distinct")
    project_a, project_b = current_project_id(str(ra)), current_project_id(str(rb))
    require(project_a != project_b, "project fixture identities overlap")
    created = []
    for tier, scope, project, content in (
        ("project", "", project_a, namespace + " project = " + values[0]),
        ("project", "", project_b, namespace + " project = " + values[1]),
        ("working", sa, "", namespace + " session = " + values[2]),
        ("working", sb, "", namespace + " session = " + values[3]),
    ):
        entry = h.post("/memory", {"tier": tier, "scope_key": scope,
                                   "project_id": project, "kind": "fact", "content": content})
        require(isinstance(entry.get("id"), str) and entry["id"], "memory seed has no id")
        created.append(entry["id"])
    require(len(set(created)) == 4, "memory seed identities overlap")
    seeded = records(h)
    ids = {e["id"] for e in seeded}
    require(ids == {e["id"] for e in before} | set(created), "unexpected memory seed state")
    preserve(before, seeded)
    rows = {e["id"]: e for e in seeded}
    for index, entry_id in enumerate(created):
        entry = rows[entry_id]
        require(values[index] in entry.get("content", ""), "memory seed content mismatch")
        require(entry.get("tier") == ("project" if index < 2 else "working"), "memory seed tier mismatch")
        if index < 2:
            require(entry.get("project_id") == (project_a, project_b)[index], "project identity mismatch")
        else:
            require(entry.get("scope_key") == (sa, sb)[index-2], "session identity mismatch")
    cases = ((sa, ra, (0, 2), (1, 3)), (sa2, ra, (0,), (1, 2, 3)),
             (sb, rb, (1, 3), (0, 2)), (sb2, rb, (1,), (0, 2, 3)))
    for sid, root, visible, forbidden in cases:
        run, _ = h.chat(sid, root, f"Search saved memory for {namespace}. Return only a JSON array of all exact FIX values visible to this session, sorted lexically. Do not change memory or files.")
        finish(run)
        try:
            answer = json.loads(run["answer"])
        except (ValueError, TypeError, KeyError):
            raise ProbeFailure("memory answer is not a JSON array")
        require(answer == sorted(values[i] for i in visible), "scope answer mismatch")
        calls = successful(run, "memory_search")
        require(calls and all(not (c.get("args") or {}).get(k) for c in calls for k in ("scope", "scope_key", "tier")),
                "default visibility search was not observed")
        results = [e for call in calls for e in tool_data(call).get("results", []) if isinstance(e, dict)]
        found = {e.get("id") for e in results if namespace in str(e.get("content", ""))}
        require(found == {created[i] for i in visible}, "search results have wrong visible memory IDs")
        encoded = json.dumps([c.get("result") for c in calls], ensure_ascii=False)
        require(all(values[i] not in encoded for i in forbidden), "cross-scope value leaked")
        require(all(c.get("tool") == "memory_search" for c in run.get("calls", [])), "unexpected tool in isolation probe")
        require(snapshot(root) == {}, "isolation probe changed workspace")
        after = records(h)
        preserve(seeded, after)
        require({e["id"] for e in after} == ids, "isolation probe changed active memory set")
    h.evidence.update({"project_ids": [project_a, project_b], "session_ids": [sa, sa2, sb, sb2],
                       "seed_entry_ids": created, "visibility_checks": len(cases)})


def run_case(case, url, work_root, model, seed, *, attested=False, transport=None, timeout=240):
    if case not in IDS:
        raise ValueError(case)
    if transport is None:
        guard(url, work_root, attested)
    elif not isinstance(transport, httpx.MockTransport):
        raise ValueError("mock transport required")
    root = Path(work_root).resolve() / (case + "-" + uuid.uuid4().hex)
    if root.is_relative_to(Path(__file__).resolve().parents[3]):
        raise ValueError("workspace outside checkout required")
    started = time.perf_counter()
    h = None
    error = None
    outcome = "unavailable"
    try:
        root.mkdir(parents=True, exist_ok=False)
        with httpx.Client(transport=transport, trust_env=False, timeout=httpx.Timeout(timeout, connect=10)) as client:
            h = Harness(url, root, model, client)
            exercise(h, seed)
        outcome = "pass"
    except ProbeFailure as exc:
        outcome, error = "fail", str(exc)
    except (ValueError, KeyError, TypeError, OSError, httpx.HTTPError) as exc:
        error = "environment or adapter: " + type(exc).__name__
    return {"id": case, "outcome": outcome, "lane": "mock_transport" if transport else "live",
            "full_agent_success": (outcome == "pass") if transport is None and outcome in {"pass", "fail"} else None,
            "failures": [error] if error else [], "runs": h.runs if h else [], "evidence": h.evidence if h else {},
            "workspace": str(root), "fixture_seed": seed, "wall_ms": round((time.perf_counter()-started)*1000, 3)}
