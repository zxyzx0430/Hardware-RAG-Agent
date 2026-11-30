"""Internal helpers for sse_adapter: parsing, state init, ToolMessage → SSE
conversion. Extracted from sse_adapter.py to keep that file under the
300-line cap.

Two groups live here:
- Pure helpers (no `state` side effects): parse_tool_content, build_source_events, ...
- State-aware internals: init_stream_state, convert_tool_message_to_sse, ...
  — these take the per-request `state` dict explicitly and mutate it;
  sse_adapter calls them by name.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from langchain_core.messages import ToolMessage

from app.api.sse import sse_event
from src.agent.context_guard import (
    ContextBudget,
    accumulate_tokens,
    check_tool_timeout,
    resolve_context_budget,
)
from src.agent.tools.groups.retrieval.search_docs import build_source_event_from_dict

logger = logging.getLogger(__name__)

# Placeholder step_index for tool_result events (v1 does not track precisely).
RESULT_STEP_INDEX: int = 0
# Only this tool may report a model-initiated permission downgrade; an MCP or
# other tool returning the same payload must not move the client's plan state.
_ENTER_PLAN_MODE_TOOL: str = "enter_plan_mode"
# Structured-field keywords that mark a ToolMessage.content as JSON worth recovering.
_ENVELOPE_MARKERS: tuple[str, ...] = ("target_pane", "results", "success", "metadata")


# ═══════════════════════════════════════════
# Pure helpers (no state side effects)
# ═══════════════════════════════════════════

def parse_tool_content(msg: ToolMessage) -> tuple[dict, bool]:
    """Parse ToolMessage content (str | dict | other) into (result_dict, success)."""
    content = msg.content
    if isinstance(content, str):
        parsed = try_parse_structured_content(content)
        if parsed is not None:
            return parsed, bool(parsed.get("success", True))
        return {"output": content}, not (msg.status or "").startswith("error")
    if isinstance(content, dict):
        return content, bool(content.get("success", True))
    return {"output": str(content)}, True


def try_parse_structured_content(content: str) -> dict | None:
    """Recover a structured dict from JSON-serialized ToolMessage content.

    Recognises ToolResultEnvelope shape (success/output/error/metadata),
    workbench shape (target_pane) and search_docs shape (results). Returns
    None when content is plain text so callers wrap it as {"output": str}.
    """
    if not _has_structured_marker(content):
        return None
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict) or not _has_structured_marker_dict(parsed):
        return None
    return parsed


def _has_structured_marker(content: str) -> bool:
    """True if the content string mentions any structured-field keyword."""
    return any(marker in content for marker in _ENVELOPE_MARKERS)


def _has_structured_marker_dict(parsed: dict) -> bool:
    """True if the parsed dict carries any structured-field key."""
    return any(marker in parsed for marker in _ENVELOPE_MARKERS)


def extract_output_text(result: dict) -> str:
    """Flatten tool result dict to a single string for hashing."""
    if not isinstance(result, dict):
        return str(result)
    return str(result.get("output") or result.get("error") or "")


def build_source_events(result: dict) -> list[str]:
    """Build source SSE events from a search_docs tool result.

    Prefers ToolResultEnvelope shape (result["data"]["results"]); falls back
    to legacy shape (result["results"]) for tools not yet migrated.
    Source IDs are taken from the result dict after request-registry allocation,
    so RAG and web_search results share one collision-free sequence.
    """
    if not isinstance(result, dict):
        return []
    results = _extract_search_results(result)
    if not isinstance(results, list) or not results:
        return []
    events: list[str] = []
    for res in results:
        if not isinstance(res, dict):
            continue
        # result dict already carries the globally-allocated srcN id.
        idx = int(str(res.get("id", "src1")).replace("src", "") or "1") - 1
        events.append(sse_event("source", build_source_event_from_dict(res, idx)))
    return events


def _extract_search_results(result: dict) -> list[Any]:
    """Pull the results array out of either envelope or legacy shape."""
    data = result.get("data")
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        return data["results"]
    legacy = result.get("results")
    return legacy if isinstance(legacy, list) else []


def is_envelope_shape(result: dict) -> bool:
    """True when result already follows ToolResultEnvelope shape."""
    return isinstance(result, dict) and "success" in result and "metadata" in result


def wrap_legacy_result_as_envelope(
    result: dict, tool_name: str, duration_ms: int, call_id: str,
) -> dict:
    """Wrap a legacy tool result dict into ToolResultEnvelope shape.

    Used when the tool has not been migrated to ToolSpec yet. The original
    dict is preserved inside `data` so the frontend keeps working.
    """
    output = result.get("output") if isinstance(result, dict) else None
    if not output:
        output = str(result)
    return {
        "success": True,
        "output": str(output),
        "data": result,
        "error": None,
        "metadata": {
            "tool_name": tool_name,
            "duration_ms": duration_ms,
            "call_id": call_id,
            "timestamp": time.time(),
        },
    }


# ═══════════════════════════════════════════
# State-aware internals (take per-request `state` dict)
# ═══════════════════════════════════════════

def init_stream_state(
    config: dict,
    model: str,
    requested_max_tokens: int | None = None,
    context_budget: ContextBudget | None = None,
) -> dict:
    """Build the per-request state dict shared by all SSE handlers."""
    from src.agent.request_context import business_session_id_from_config

    session_id = business_session_id_from_config(config) or config.get(
        "configurable", {},
    ).get("thread_id", "?")
    session_window = None
    if context_budget is None:
        session_window = _load_session_context_window(session_id)
        config_window = config.get("configurable", {}).get("context_window")
        if type(config_window) is int and config_window > 0:
            session_window = (
                config_window if session_window is None
                else min(session_window, config_window)
            )
        if requested_max_tokens is None and type(session_window) is int and session_window > 0:
            from src.llm.model_registry import get_registered_max_tokens

            declared = get_registered_max_tokens(model) or 4096
            requested_max_tokens = min(declared, max(1, session_window // 4))
        context_budget = resolve_context_budget(
            model, session_window, requested_max_tokens,
        )
    return {
        "step_index": 0, "call_history": [], "session_id": session_id,
        "context_budget": context_budget,
        "token_limit": context_budget.token_limit,
        "context_window": context_budget.effective_window,
        "compaction_window": context_budget.prompt_window,
        "session_context_window": session_window,
        "model": model,
        "requested_max_tokens": requested_max_tokens,
        "text_buffer": "",
    }


def _load_session_context_window(session_id: str) -> int | None:
    """Read context_window from the session row, if the column exists."""
    if not session_id or session_id == "?":
        return None
    from sqlalchemy.exc import SQLAlchemyError
    from app.db.database import SessionLocal
    from app.db.models import Session as SessionModel
    try:
        with SessionLocal() as db:
            row = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    except SQLAlchemyError:
        # A missing/unmigrated session table only means the window is unknown;
        # the budget falls back to its conservative default.
        return None
    return getattr(row, "context_window", None) if row else None


def check_active_tool_timeouts(call_start_time: dict[str, float]) -> None:
    """Wall-clock fallback: check all active tool calls for timeout.

    Spec agent-reliability-batch 实现风险 #1: if a tool hangs and never
    returns a ToolMessage, the per-call check in convert_tool_message_to_sse
    won't fire. This runs on every chunk to catch hung calls.
    """
    for call_id in list(call_start_time.keys()):
        check_tool_timeout(call_start_time, call_id)


def convert_tool_message_to_sse(
    msg: ToolMessage, call_start_time: dict[str, float], state: dict | None = None,
) -> str:
    """Convert a ToolMessage into a tool_result SSE event.

    - tool_result.result field carries ToolResultEnvelope shape (legacy
      results are wrapped on the fly by wrap_legacy_result_as_envelope).
    - Large binary payloads (e.g. image_generation base64) are kept in the
      SSE event sent to the frontend but stripped from msg.content so the
      LLM does not blow its context window on the next reasoning step.
    - When state is provided, accumulate token cost. state may be None for
      legacy callers — guard every access.
    """
    call_id = msg.tool_call_id or ""
    check_tool_timeout(call_start_time, call_id)
    start_time = call_start_time.pop(call_id, time.time())
    duration_ms = int((time.time() - start_time) * 1000)
    result, success = parse_tool_content(msg)
    tool_name = msg.name or ""
    logger.info("tool_result call_id=%s tool=%s duration=%sms", call_id, tool_name, duration_ms)
    if state is not None:
        accumulate_tokens(result, state)
        state.get("pending_tool_calls", set()).discard(call_id)
    envelope = _ensure_envelope_shape(result, tool_name, duration_ms, call_id)
    if (
        state is not None
        and tool_name == _ENTER_PLAN_MODE_TOOL
        and _agent_plan_entered(envelope)
    ):
        state["permission_mode"] = "plan"
    events = _assemble_tool_result_events(tool_name, call_id, duration_ms, success, envelope)
    # Compact the in-graph ToolMessage so subsequent LLM calls don't ingest
    # megabyte-sized base64 strings.
    _compact_tool_message_for_llm(msg, result, tool_name)
    return "\n".join(events)


def _ensure_envelope_shape(
    result: dict, tool_name: str, duration_ms: int, call_id: str,
) -> dict:
    """Return a ToolResultEnvelope-shaped dict, wrapping legacy results on the fly."""
    if is_envelope_shape(result):
        return result
    return wrap_legacy_result_as_envelope(result, tool_name, duration_ms, call_id)


# Threshold above which a base64 payload is replaced by a length marker in the
# ToolMessage content passed back to the LLM. The full payload is still streamed
# to the frontend via the tool_result SSE event.
_IMAGE_B64_COMPACT_THRESHOLD: int = 1000


def _compact_tool_message_for_llm(msg: ToolMessage, result: dict, tool_name: str) -> None:
    """Mutate msg.content to hide large binary payloads from the LLM context.

    LangGraph's ToolNode serialises the tool return value into ToolMessage.content
    and feeds it back to the model. For image_generation this can be >1MB of
    base64, causing context_length_exceeded on the next reasoning step. We keep
    the full payload in the SSE event (frontend already rendered the image) but
    replace it with a short marker inside the in-graph message.
    """
    if tool_name != "image_generation":
        return
    data = result.get("data") if isinstance(result.get("data"), dict) else None
    if not data:
        return
    b64 = data.get("image_base64")
    if not isinstance(b64, str) or len(b64) <= _IMAGE_B64_COMPACT_THRESHOLD:
        return
    compact = dict(result)
    compact_data = dict(data)
    compact_data["image_base64"] = f"<base64 image, {len(b64)} chars>"
    compact["data"] = compact_data
    try:
        msg.content = json.dumps(compact)
    except (TypeError, ValueError):
        logger.warning("image_generation tool_result compaction failed")


def _assemble_tool_result_events(
    tool_name: str, call_id: str, duration_ms: int, success: bool, envelope: dict,
) -> list[str]:
    """Emit source events (search_docs / web_search), optional todo_update, then tool_result."""
    events: list[str] = []
    if tool_name in ("search_docs", "web_search"):
        events.extend(build_source_events(envelope))
    _maybe_emit_todo_update(events, envelope)
    _maybe_emit_plan_update(events, envelope)
    if tool_name == _ENTER_PLAN_MODE_TOOL:
        _maybe_emit_permission_mode_changed(events, envelope)
    timing = (envelope.get("metadata") or {}).get("retrieval_timing") if tool_name == "search_docs" else None
    events.append(sse_event("tool_result", {
        **({"retrieval_timing": timing} if isinstance(timing, dict) else {}),
        "call_id": call_id,
        "tool": tool_name,
        "result": _safe_skill_result_for_sse(tool_name, envelope),
        "duration": duration_ms,  # field name aligns with frontend (value in ms)
        "success": success,
        "step_index": RESULT_STEP_INDEX,
        "end_timestamp": time.time(),
    }))
    return events


_SKILL_BODY_TOOL_NAMES = frozenset({"load_skill", "read_skill_resource"})
_SKILL_SAFE_RESULT_FIELDS = frozenset({
    "skill_id", "content_hash", "path", "stage", "success",
})


def _safe_skill_result_for_sse(tool_name: str, envelope: dict) -> dict:
    """Strip instruction/resource bodies from client-visible skill tool events."""
    if tool_name not in _SKILL_BODY_TOOL_NAMES:
        return envelope
    source_data = envelope.get("data")
    safe_data = None
    if isinstance(source_data, dict):
        selected = {
            key: source_data[key]
            for key in _SKILL_SAFE_RESULT_FIELDS
            if key in source_data
        }
        safe_data = selected or None
    success = bool(envelope.get("success"))
    stage = safe_data.get("stage") if safe_data else None
    if success and stage == "instructions":
        output = "Skill instructions loaded"
    elif success and stage == "resource":
        output = "Skill resource loaded"
    else:
        output = "Skill operation completed" if success else "Skill operation failed"
    error = envelope.get("error")
    safe_error = None
    if not success:
        error_type = error.get("error_type") if isinstance(error, dict) else None
        safe_error = {
            "error_type": error_type if isinstance(error_type, str) else "SKILL_READ_FAILED",
            "error_message": "Skill content could not be loaded",
            "suggestion": "Check that the selected skill is enabled and unchanged.",
            "retryable": bool(error.get("retryable")) if isinstance(error, dict) else False,
        }
    return {
        **envelope,
        "output": output,
        "data": safe_data,
        "error": safe_error,
    }


def _maybe_emit_todo_update(events: list[str], envelope: dict) -> None:
    """If the tool result is from todo_write, emit a todo_update SSE event."""
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else None
    if data is None:
        data = envelope if "_todo_update" in envelope else {}
    if data.get("_todo_update"):
        todos = data.get("todos")
        if isinstance(todos, list):
            events.append(sse_event("todo_update", {"todos": todos}))


def _maybe_emit_plan_update(events: list[str], envelope: dict) -> None:
    """If the tool result is from submit_plan, emit a plan_update SSE event."""
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else None
    if data is None:
        data = envelope if "_plan_update" in envelope else {}
    if data.get("_plan_update") and isinstance(data.get("plan"), dict):
        events.append(sse_event("plan_update", {"plan": data["plan"]}))


def _envelope_data(envelope: dict) -> dict:
    """Return the tool result payload, tolerating unwrapped legacy results."""
    data = envelope.get("data")
    return data if isinstance(data, dict) else envelope


def _agent_plan_entered(envelope: dict) -> bool:
    return bool(_envelope_data(envelope).get("_agent_plan_entered"))


def _maybe_emit_permission_mode_changed(events: list[str], envelope: dict) -> None:
    """Emit the Agent-initiated plan downgrade as its own SSE event."""
    data = _envelope_data(envelope)
    if not data.get("_agent_plan_entered"):
        return
    reason = data.get("reason")
    events.append(sse_event("permission_mode_changed", {
        "permission_mode": "plan",
        "source": "agent",
        "reason": reason if isinstance(reason, str) else "",
    }))


def _valid_skill_trace_id(value: Any) -> bool:
    """Check trace IDs with the same package ID rule used by SkillRepository."""
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        return False
    from src.skills.errors import SkillValidationError
    from src.skills.repository import SkillRepository

    try:
        SkillRepository._validate_id(value)
    except SkillValidationError:
        return False
    return True


def _valid_skill_trace_path(value: Any) -> str | None:
    """Allow only normalized, supported relative Skill resources."""
    if not isinstance(value, str) or not 1 <= len(value) <= 1024:
        return None
    from src.skills.errors import SkillValidationError
    from src.skills.format import normalize_relative_path
    from src.skills.repository import SkillRepository

    try:
        normalized = normalize_relative_path(value)
    except SkillValidationError:
        return None
    if normalized != value or not SkillRepository._is_supported_resource(normalized):
        return None
    return normalized


def project_skill_tool_args_for_sse(tool_name: str, args: Any) -> Any:
    """Project exact Skill tool arguments to their safe client-visible form."""
    if tool_name not in _SKILL_BODY_TOOL_NAMES:
        return args
    if not isinstance(args, dict) or not _valid_skill_trace_id(args.get("skill_id")):
        return {}
    safe_args = {"skill_id": args["skill_id"]}
    if tool_name == "read_skill_resource":
        path = _valid_skill_trace_path(args.get("path"))
        if path is None:
            return {}
        safe_args["path"] = path
    return safe_args
