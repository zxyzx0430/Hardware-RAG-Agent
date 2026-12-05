"""Stream evidence of a real, approval-bound tool dispatch.

The pending call already has a proposal event on the pre-pause stream. A
standalone resume stream also needs an execution event, but only once the
router passes its normal gates and claims a real invocation.

Both product frames use the existing tool_call event. A consumer presents one
tool step per call_id and can distinguish proposal from execution via phase.
The real tool_result still determines whether that step succeeded.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator
import time

_APPROVED_CALL: ContextVar[str | None] = ContextVar("approved_dispatch_call", default=None)


@dataclass(frozen=True)
class ApprovedDispatch:
    call_id: str
    tool: str
    args: dict[str, Any]
    risk_level: str
    timestamp: float


@contextmanager
def bind_approved_dispatch(call_id: str | None) -> Iterator[None]:
    token = _APPROVED_CALL.set(call_id if type(call_id) is str and call_id else None)
    try:
        yield
    finally:
        _APPROVED_CALL.reset(token)


def approved_dispatch_stream_enabled() -> bool:
    return _APPROVED_CALL.get() is not None


def emit_approved_dispatch(
    call_id: str,
    tool: str,
    args: dict[str, Any],
    risk_level: str,
    decision_source: str,
    *,
    external: bool,
) -> None:
    if decision_source != "user_allow" or not call_id or _APPROVED_CALL.get() != call_id:
        return
    from langgraph.config import get_stream_writer
    from src.agent.sse_helpers import project_skill_tool_args_for_sse

    # Stream only the normal client-visible arguments. External arguments can
    # have secrets, including schema defaults inaccessible to the user.
    safe_args = {} if external else project_skill_tool_args_for_sse(tool, args)
    get_stream_writer()(ApprovedDispatch(call_id, tool, dict(safe_args), risk_level, time.time()))


def is_current_approved_dispatch(value: object) -> bool:
    return type(value) is ApprovedDispatch and _APPROVED_CALL.get() == value.call_id
