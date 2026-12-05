"""Read verified invocation history using only the active host TOOL scope."""
from __future__ import annotations

import json

from app.api.tool_events import get_tool_event_scope
from app.api.tool_observations import ToolObservationScope, make_tool_observation_scope
from src.agent.exceptions import ToolContext


def invocation_read_scope(ctx: ToolContext) -> ToolObservationScope | None:
    """Do not trust model locators or a standalone tool-context identity."""
    scope = get_tool_event_scope()
    if scope is None or scope.session_id != ctx.session_id:
        return None
    expected = make_tool_observation_scope(
        scope.principal_hash, scope.session_id, scope.request_id, scope.session_epoch,
    )
    if ctx.tool_observation_scope is not None and ctx.tool_observation_scope != expected:
        return None
    return expected


def in_budget(value: dict, maximum: int) -> bool:
    return len(json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False,
    ).encode("utf-8")) <= maximum


def bounded_index(records: list[dict], notice: str, byte_budget: int) -> dict | None:
    result = {
        "output": notice,
        "available": True,
        "untrusted_history": True,
        "permission_granted": False,
        "completion_verified": False,
        "archived_invocations": [],
        "has_more": False,
    }
    for record in records:
        result["archived_invocations"].append(record)
        if not in_budget(result, byte_budget):
            result["archived_invocations"].pop()
            result["has_more"] = True
            break
    return result if in_budget(result, byte_budget) else None
