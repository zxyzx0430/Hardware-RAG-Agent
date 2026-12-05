"""ToolRouter — unified dispatch entry point with request-scoped safety checks.

Dispatch flow per call:
  1. find tool in registry           -> TOOL_NOT_FOUND envelope on miss
  2. validate input_schema           -> INVALID_ARGS envelope on failure
  3. asyncio.wait_for(execute)       -> TIMEOUT / EXEC_ERROR envelope on raise
                                        (business-level exceptions caught inside
                                        execute are NOT intercepted here)
  4. wrap into ToolResultEnvelope
  5. output_schema soft-validation   -> warning log only (never blocks)
  6. preserve the original tool output and metadata without truncation
  7. audit_recorder.record           -> silent on DB failure
  8. commit an eligible canonical result observation
  9. return the complete envelope with archive status

Loop detection was removed (v2 suggestion 3: converged to the streaming
layer in sse_helpers). General permission is checked UPSTREAM by
PermissionClassifier at the pre-ToolNode stage. This router preserves the
request's knowledge-base scope independently of Skills mode and does not
filter ordinary tools or MCP tools. ToolSpec._arun delegates here; dispatch
calls spec.execute (NOT _arun) so there is no recursion.

Spec: industrial-tool-runtime §ADDED Requirements (ToolRouter).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from src.agent.core.toolkit.audit_recorder import AuditRecord, AuditRecorder
from src.agent.core.toolkit.tool_result_envelope import (
    ErrorDetail,
    ResultMetadata,
    ToolResultEnvelope,
)
from src.agent.core.toolkit.tool_spec import ToolSpec
from src.agent.core.toolkit.tool_output_budget import (
    apply_plan_output_budget,
    plan_budget_preflight,
)
from src.agent import tool_idempotency
from src.agent.exceptions import ToolContext
from src.agent.plan_policy import PLAN_MODE, is_allowed_in_plan_mode

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════
# Error tags (flow into ErrorDetail.error_type)
# ═══════════════════════════════════════════

ERR_NOT_FOUND: str = "TOOL_NOT_FOUND"
ERR_INVALID_ARGS: str = "INVALID_ARGS"
ERR_TIMEOUT: str = "TIMEOUT"
ERR_EXEC: str = "EXEC_ERROR"
ERR_OUTPUT_SCHEMA: str = "OUTPUT_SCHEMA_VIOLATION"
ERR_SKILLS_READ_ONLY: str = "KB_SCOPE_MISMATCH"

SUGGEST_INVALID_ARGS: str = "请检查参数类型与必填字段。"
SUGGEST_TIMEOUT: str = "请缩小查询范围或拆分任务后重试。"
SUGGEST_EXEC: str = "工具执行异常，请联系管理员或重试。"
SUGGEST_NOT_FOUND: str = "工具未注册，请检查工具名拼写。"

# Retained for compatibility; dispatch no longer truncates tool output.
OUTPUT_TRUNCATE_THRESHOLD: int = 8000
_TRUNCATE_SUFFIX: str = "...(已截断，完整数据见 data)"

# Result-dict keys lifted into envelope.metadata instead of envelope.data.
_LIFTED_RESULT_KEYS: tuple[str, ...] = ("output", "kb_coverage_hint", "reranker", "retrieval_timing")

# Tools phrase failures as "Error: ..." or "Error reading file: ...". Prose that
# merely starts with the word (e.g. "Error handling notes") must not match.
_ERROR_OUTPUT_RE = re.compile(r"^Error(?::\s|\s+(?:reading|writing|opening|failed|not)\b)")

# ═══════════════════════════════════════════
# Module-level registry
# ═══════════════════════════════════════════

_TOOL_REGISTRY: dict[str, ToolSpec] = {}
_default_router: "ToolRouter | None" = None


def register(spec: ToolSpec) -> None:
    """Register a ToolSpec instance under its `name`."""
    _TOOL_REGISTRY[spec.name] = spec
    logger.info("tool_registered name=%s risk=%s", spec.name, spec.risk_level.value)


def unregister(name: str) -> bool:
    """Remove a tool from the registry. Returns True if it was present.

    Used by MCPServerManager.stop to drop a disconnected server's tools
    (spec v2 §4.3 dynamic unregister).
    """
    existed = name in _TOOL_REGISTRY
    _TOOL_REGISTRY.pop(name, None)
    if existed:
        logger.info("tool_unregistered name=%s", name)
    return existed


def list_registered_tools() -> list[ToolSpec]:
    """Return all currently registered ToolSpec instances (snapshot)."""
    return list(_TOOL_REGISTRY.values())


@dataclass
class _DispatchState:
    """Mutable per-dispatch context passed between internal steps.

    Encapsulating call_id/spec/args/ctx/start_ms keeps every helper signature
    within the project's max-params <= 3 rule (spec §Code 规范).
    """
    call_id: str
    spec: ToolSpec
    args: dict[str, Any]
    ctx: ToolContext
    start_ms: int


class ToolRouter:
    """Dispatch tools; permission checks and exact MCP grants remain enforced."""

    def __init__(self, audit_recorder: AuditRecorder) -> None:
        self.audit_recorder = audit_recorder

    @classmethod
    def get_default(cls) -> "ToolRouter":
        """Return a process-wide default router with a fresh recorder.

        Used by ToolSpec._arun when the agent_factory has not injected a
        per-request router. Per-request routers are preferred for production flows.
        """
        global _default_router
        if _default_router is None:
            _default_router = cls(AuditRecorder())
        return _default_router

    async def dispatch(
        self,
        call_id: str,
        tool_name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        decision: str = "allow",
        decision_source: str = "auto_allow",
        tool_spec: ToolSpec | None = None,
    ) -> dict[str, Any]:
        """Run a request-scoped spec, or fall back to the registry for legacy callers.

        When ``tool_spec`` is supplied, its name must match ``tool_name``;
        mismatches fail closed instead of falling back to a global instance.
        """
        start_ms = _now_ms()
        if tool_spec is not None and tool_spec.name != tool_name:
            logger.error(
                "tool_spec_name_mismatch requested=%s provided=%s",
                tool_name,
                tool_spec.name,
            )
            return _with_observation_status(
                _spec_mismatch_envelope(
                    tool_name, tool_spec.name, call_id, start_ms
                )
            )
        spec = tool_spec if tool_spec is not None else _TOOL_REGISTRY.get(tool_name)
        if spec is None:
            return _with_observation_status(
                _not_found_envelope(tool_name, call_id, start_ms)
            )
        state = _DispatchState(call_id, spec, args, ctx, start_ms)
        if getattr(ctx, "permission_mode", "default") == PLAN_MODE and not is_allowed_in_plan_mode(spec.name, args):
            envelope = _error_envelope(
                state,
                "PLAN_MODE_READ_ONLY",
                "Plan mode is read-only; submit a plan before executing this tool.",
                "计划模式只读：请先 submit_plan，等用户批准后再执行。",
            )
            self.audit_recorder.record(
                AuditRecord(call_id, spec, args, envelope, "deny", "plan_mode_read_only", ctx)
            )
            return _with_observation_status(envelope)
        if tool_name == "install_github_skill":
            # Only the request-local install tool with its exact one-shot host
            # grant may write Skills; direct/global dispatch cannot satisfy this.
            from src.agent.tools.groups.skills.install_tool import SkillInstallTool

            request_tool = ctx.request_tools.get(tool_name)
            if (
                type(spec) is not SkillInstallTool
                or tool_spec is not spec
                or request_tool is not spec
                or not spec.authorize_dispatch(ctx, args)
            ):
                envelope = _error_envelope(
                    state,
                    "PERMISSION_DENIED",
                    "This Skill installation is not bound to an active, unconsumed chat authorization.",
                    "请从原聊天请求重新发起技能安装；当前调用没有修改任何技能文件。",
                )
                self.audit_recorder.record(
                    AuditRecord(
                        call_id, spec, {}, envelope, "deny",
                        "skill_install_grant_required", ctx,
                    )
                )
                return _with_observation_status(envelope)
            decision, decision_source = "allow", "explicit_chat_skill_install"
        if not _skills_mode_allows(spec, ctx):
            envelope = _skills_read_only_envelope(spec, call_id, start_ms)
            self.audit_recorder.record(
                AuditRecord(call_id, spec, args, envelope, "deny", "kb_scope_mismatch", ctx)
            )
            return _with_observation_status(envelope)
        external = spec.mcp_info is not None
        authorization = ctx.mcp_authorization
        audit_args = {"mcp_arguments": "omitted"} if external else args
        if external or authorization is not None:
            granted, source = authorization.dispatch_decision(call_id, spec, args) if authorization is not None else (False, "mcp_confirmation_required")
            if not granted:
                envelope = _error_envelope(state, "PERMISSION_DENIED", "This exact tool call is not authorized.", "请确认当前工具和参数，或重新发送请求。")
                self.audit_recorder.record(AuditRecord(call_id, spec, audit_args, envelope, "deny", source, ctx))
                return _with_observation_status(envelope)
            if external or source != "auto_allow":
                decision, decision_source = "allow", source
        notice = plan_budget_preflight(spec.name, ctx)
        if notice is not None:
            notice_envelope = ToolResultEnvelope(**notice)
            self.audit_recorder.record(
                AuditRecord(
                    call_id, spec, audit_args, notice_envelope,
                    "deny", "plan_output_budget", ctx,
                )
            )
            return notice
        ledger = tool_idempotency.ToolInvocationLedger.maybe(
            run_id=getattr(ctx, "run_id", None),
            call_id=call_id,
            spec=spec,
            args=args,
            start_ms=start_ms,
        )
        claim = ledger.preflight() if ledger is not None else None
        if claim is not None and claim.action != tool_idempotency.ACTION_EXECUTE:
            return self._finish_ledger_decision(
                claim, call_id, spec, audit_args, ctx,
            )
        invalid = _validate_args(state)
        if invalid is not None:
            self.audit_recorder.record(
                AuditRecord(
                    call_id, spec, audit_args, invalid,
                    decision, decision_source, ctx,
                )
            )
            return _with_observation_status(invalid)
        if ledger is not None:
            race = ledger.begin(claim)
            if race is not None and race.action != tool_idempotency.ACTION_EXECUTE:
                return self._finish_ledger_decision(
                    race, call_id, spec, audit_args, ctx,
                )
        from app.api.tool_invocation_archive import archive_dispatched_invocation, capture_invocation
        invocation_capture = capture_invocation(ctx, spec, call_id, args)
        capture = self._begin_change_capture(call_id, spec, args, ctx)
        from src.agent.approval_dispatch import emit_approved_dispatch

        emit_approved_dispatch(
            call_id, spec.name, args, spec.risk_level.value, decision_source,
            external=external,
        )
        envelope = await self._run_pipeline(state, validated=True)
        self._finish_change_capture(capture, envelope)
        invocation_reference = archive_dispatched_invocation(invocation_capture, ctx, envelope)
        reference = _archive_tool_observation(envelope, spec, ctx)
        result = _with_observation_status(envelope, reference, invocation_reference=invocation_reference)
        if ledger is not None:
            ledger.finish(envelope, result, reference)
        self.audit_recorder.record(
            AuditRecord(call_id, spec, audit_args, envelope, decision, decision_source, ctx)
        )
        return apply_plan_output_budget(result, spec.name, ctx)

    def _finish_ledger_decision(
        self,
        decision: tool_idempotency.LedgerDecision,
        call_id: str,
        spec: ToolSpec,
        audit_args: dict[str, Any],
        ctx: ToolContext,
    ) -> dict[str, Any]:
        """Audit and return a replay/blocked result without executing the tool."""
        envelope = ToolResultEnvelope(**decision.result)
        self.audit_recorder.record(
            AuditRecord(
                call_id, spec, audit_args, envelope,
                "allow" if decision.action == tool_idempotency.ACTION_REPLAY else "deny",
                decision.audit_source or "idempotency_guard",
                ctx,
            )
        )
        return apply_plan_output_budget(
            _with_observation_status(envelope), spec.name, ctx,
        )

    async def _run_pipeline(
        self, state: _DispatchState, *, validated: bool = False,
    ) -> ToolResultEnvelope:
        """Validate args, execute, wrap and soft-validate, then preserve output."""
        if not validated:
            invalid = _validate_args(state)
            if invalid is not None:
                return invalid
        result, error = await self._run_with_timeout(state)
        envelope = _build_envelope(state, result, error)
        self._validate_output_schema(state, envelope)
        return self._truncate_long_output(envelope)

    def _begin_change_capture(
        self, call_id: str, spec: ToolSpec, args: dict[str, Any], ctx: ToolContext,
    ) -> Any:
        try:
            from src.agent import change_capture
            return change_capture.begin_capture(call_id, spec, args, ctx)
        except Exception:
            logger.debug("change capture begin failed", exc_info=True)
            return None

    def _finish_change_capture(self, capture: Any, envelope: ToolResultEnvelope) -> None:
        if capture is None:
            return
        try:
            from src.agent import change_capture
            change_capture.finish_capture(capture, envelope)
        except Exception:
            logger.debug("change capture finish failed", exc_info=True)

    async def _run_with_timeout(
        self, state: _DispatchState
    ) -> tuple[dict[str, Any] | None, tuple[str, Exception] | None]:
        """Execute spec.execute under asyncio.wait_for with retry on timeout.

        Returns (result_dict, None) on success, (None, (error_tag, exc)) on
        non-business failure. Business-level exceptions caught inside execute
        never reach here — they are returned as part of result_dict.
        """
        timeout = state.spec.timeout_seconds
        last_exc: Exception | None = None
        # A transport retry is re-execution. Only read-only tools may repeat
        # inside one call_id; side-effectful tools leave the timeout as a
        # recorded failure/unknown instead of risking a second side effect.
        side_effect = tool_idempotency.classify_side_effect(state.spec, state.args)
        retries = (
            state.spec.max_retries
            if state.spec.mcp_info is None
            and side_effect == tool_idempotency.SIDE_EFFECT_READ_ONLY
            else 0
        )
        for _ in range(retries + 1):
            try:
                result = await asyncio.wait_for(
                    state.spec.execute(state.args, state.ctx),
                    timeout=timeout,
                )
                return (result, None)
            except asyncio.TimeoutError as exc:
                last_exc = exc
                continue
            except Exception as exc:  # noqa: BLE001 — non-business, surface to envelope
                return (None, (ERR_EXEC, exc))
        return (None, (ERR_TIMEOUT, last_exc or asyncio.TimeoutError()))

    def _validate_output_schema(
        self, state: _DispatchState, envelope: ToolResultEnvelope
    ) -> None:
        """Soft-validate envelope.data against spec.output_schema.

        Warning-only: logs a mismatch but NEVER blocks the call (spec v2
        suggestion 1). Skipped for error envelopes and tools without schema.
        """
        schema = getattr(state.spec, "output_schema", None)
        if schema is None or not envelope.success or envelope.data is None:
            return
        try:
            schema(**envelope.data)
        except Exception as exc:  # noqa: BLE001 — soft, never raise
            logger.warning(
                "output_schema_violation tool=%s err=%s", state.spec.name, exc
            )

    def _truncate_long_output(
        self, envelope: ToolResultEnvelope
    ) -> ToolResultEnvelope:
        """Compatibility entry point that returns the complete envelope unchanged."""
        return envelope


# ═══════════════════════════════════════════
# Envelope builders (pure helpers)
# ═══════════════════════════════════════════


def _now_ms() -> int:
    """Current wall-clock time in milliseconds (int)."""
    return int(time.time() * 1000)


def _validate_args(state: _DispatchState) -> ToolResultEnvelope | None:
    """Validate args against spec.args_schema. Returns error envelope or None."""
    schema = getattr(state.spec, "args_schema", None)
    if schema is None:
        return None
    try:
        if isinstance(schema, dict):
            from src.mcp.client import compile_input_schema, validate_tool_arguments
            validate_tool_arguments(compile_input_schema(schema), state.args)
        else:
            schema(**state.args)
        return None
    except Exception as exc:  # noqa: BLE001 — surface as INVALID_ARGS envelope
        if state.spec.mcp_info is not None:
            return _error_envelope(state, ERR_INVALID_ARGS, "Invalid external tool arguments.", SUGGEST_INVALID_ARGS)
        logger.info("invalid_args tool=%s err=%s", state.spec.name, exc)
        return _error_envelope(state, ERR_INVALID_ARGS, str(exc), SUGGEST_INVALID_ARGS)


def _build_envelope(
    state: _DispatchState,
    result: dict[str, Any] | None,
    error: tuple[str, Exception] | None,
) -> ToolResultEnvelope:
    """Wrap execute result or error into a ToolResultEnvelope."""
    if error is not None:
        tag, exc = error
        if state.spec.mcp_info is not None:
            from src.mcp.client import MCPCallError
            if isinstance(exc, MCPCallError):
                message = str(exc) + ("; execution outcome is unknown" if exc.unknown_result else "")
                return _error_envelope(state, "MCP_" + exc.code.upper(), message, "请检查 MCP 服务状态；结果不确定时不要自动重试。")
            return _error_envelope(state, "MCP_EXEC_ERROR", "External tool execution failed; its result may be unknown.", "请检查 MCP 服务状态，不要自动重复执行。")
        return _error_envelope(state, tag, str(exc), _suggestion_for(tag))
    return _success_envelope(state, result or {})


def _result_reports_failure(result: dict[str, Any]) -> str | None:
    """Return an error code when the tool's own result says it failed.

    Some tools signal failure by returning ``{"error": ...}`` or an
    ``"Error: ..."`` output instead of raising. Treating those as success makes
    the agent believe a missing file was read or a fetch succeeded.
    """
    error = result.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict):
        code = error.get("code") or error.get("message")
        if isinstance(code, str) and code.strip():
            return code.strip()
    output = result.get("output")
    if isinstance(output, str) and _ERROR_OUTPUT_RE.match(output):
        rest = output.split(":", 1)[-1].strip() if ":" in output else output
        return rest or "tool_error"
    if result.get("success") is False:
        return "tool_reported_failure"
    return None


def _success_envelope(
    state: _DispatchState, result: dict[str, Any]
) -> ToolResultEnvelope:
    """Build an envelope from execute's result dict.

    A result that carries ``error`` / ``success: false`` / an ``"Error: ..."``
    output is a failure, not a success with an error string inside it.
    """
    failure = _result_reports_failure(result)
    if failure is not None:
        return _error_envelope(
            state,
            "TOOL_REPORTED_ERROR",
            failure,
            "工具返回了错误结果；不要把它当作已成功执行。",
        )
    data = {
        k: v for k, v in result.items() if k not in _LIFTED_RESULT_KEYS
    } or None
    return ToolResultEnvelope(
        success=True,
        output=str(result.get("output", "")),
        data=data,
        error=None,
        metadata=_metadata(
            state,
            result.get("kb_coverage_hint"),
            _reranker_payload(result.get("reranker")),
            _reranker_payload(result.get("retrieval_timing")),
        ),
    )


def _reranker_payload(value: Any) -> dict[str, Any] | None:
    """Accept only dict-shaped reranker status lifted from a tool result."""
    return value if isinstance(value, dict) else None


def _error_envelope(
    state: _DispatchState,
    error_type: str,
    message: str,
    suggestion: str,
) -> ToolResultEnvelope:
    """Build a failure envelope. output is empty so the LLM is not confused."""
    retryable = state.spec.mcp_info is None and error_type in (ERR_TIMEOUT, ERR_EXEC)
    return ToolResultEnvelope(
        success=False,
        output="",
        data=None,
        error=ErrorDetail(
            error_type=error_type,
            error_message=message,
            suggestion=suggestion,
            retryable=retryable,
        ),
        metadata=_metadata(state),
    )


def _not_found_envelope(tool_name: str, call_id: str, start_ms: int) -> ToolResultEnvelope:
    """Build a TOOL_NOT_FOUND envelope (used before _DispatchState exists)."""
    return ToolResultEnvelope(
        success=False,
        output="",
        data=None,
        error=ErrorDetail(
            error_type=ERR_NOT_FOUND,
            error_message=f"tool '{tool_name}' is not registered",
            suggestion=SUGGEST_NOT_FOUND,
            retryable=False,
        ),
        metadata=ResultMetadata(
            tool_name=tool_name,
            duration_ms=_now_ms() - start_ms,
            call_id=call_id,
        ),
    )


def _spec_mismatch_envelope(
    tool_name: str, provided_name: str, call_id: str, start_ms: int
) -> ToolResultEnvelope:
    """Build a safe resolution error for a mismatched request-local spec."""
    return ToolResultEnvelope(
        success=False,
        output="",
        data=None,
        error=ErrorDetail(
            error_type=ERR_NOT_FOUND,
            error_message=(
                f"provided tool spec '{provided_name}' does not match requested tool '{tool_name}'"
            ),
            suggestion="Pass the matching ToolSpec instance or omit it to use the registry.",
            retryable=False,
        ),
        metadata=ResultMetadata(
            tool_name=tool_name,
            duration_ms=_now_ms() - start_ms,
            call_id=call_id,
        ),
    )


def _metadata(
    state: _DispatchState,
    hint: str | None = None,
    reranker: dict[str, Any] | None = None,
    retrieval_timing: dict[str, Any] | None = None,
) -> ResultMetadata:
    """Build ResultMetadata with elapsed time + optional lifted result fields."""
    return ResultMetadata(
        tool_name=state.spec.name,
        duration_ms=_now_ms() - state.start_ms,
        call_id=state.call_id,
        kb_coverage_hint=hint,
        reranker=reranker,
        retrieval_timing=retrieval_timing,
    )


def _suggestion_for(tag: str) -> str:
    """Map an error tag to a user-facing suggestion string."""
    mapping: dict[str, str] = {
        ERR_TIMEOUT: SUGGEST_TIMEOUT,
        ERR_EXEC: SUGGEST_EXEC,
        ERR_INVALID_ARGS: SUGGEST_INVALID_ARGS,
        ERR_NOT_FOUND: SUGGEST_NOT_FOUND,
    }
    return mapping.get(tag, SUGGEST_EXEC)


def _archive_tool_observation(
    envelope: ToolResultEnvelope,
    spec: ToolSpec,
    ctx: ToolContext,
) -> str | None:
    """Best-effort persist the exact canonical envelope outside audit metadata."""
    excluded_tools = {
        "import_skill",
        "preview_skill_import",
        "read_tool_observation",
    }
    if spec.name in excluded_tools:
        return None
    skill_body_fields = {
        "load_skill": "instructions",
        "read_skill_resource": "content",
    }
    body_field = skill_body_fields.get(spec.name)
    if body_field is not None and (
        envelope.success is not True
        or not isinstance(envelope.data, dict)
        or not isinstance(envelope.data.get(body_field), str)
    ):
        return None
    scope = getattr(ctx, "tool_observation_scope", None)
    if scope is None:
        return None
    try:
        canonical_envelope = json.dumps(
            envelope.model_dump(mode="json"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
        from app.api.tool_observations import archive_tool_observation

        return archive_tool_observation(canonical_envelope, spec.name, scope)
    except Exception:
        logger.warning("tool observation archive unavailable")
        return None


def _with_observation_status(
    envelope: ToolResultEnvelope,
    reference: str | None = None,
    *,
    invocation_reference: str | None = None,
) -> dict[str, Any]:
    """Expose independently verified locators, retaining the V1 contract."""
    result = envelope.model_dump()
    metadata = result.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        result["metadata"] = metadata
    metadata["hwrag_tool_observation_archived"] = reference is not None
    if reference is not None:
        metadata["hwrag_tool_observation_ref"] = reference
    if invocation_reference is not None:
        metadata["hwrag_tool_invocation_ref"] = invocation_reference
    return result


def _skills_mode_allows(spec: ToolSpec, ctx: ToolContext) -> bool:
    """Keep KB tools aligned with request scope independently of Skills mode."""
    if spec.name not in {"search_docs", "list_kb_docs"}:
        return True
    configured_scope = getattr(spec, "_kb_ids", None)
    configured_scope = tuple(configured_scope) if configured_scope else None
    request_scope = tuple(ctx.kb_scope) if ctx.kb_scope else None
    return configured_scope == request_scope


def _skills_read_only_envelope(
    spec: ToolSpec, call_id: str, start_ms: int,
) -> ToolResultEnvelope:
    """Return a content-free denial envelope when a KB tool exceeds request scope."""
    return ToolResultEnvelope(
        success=False,
        output="",
        data=None,
        error=ErrorDetail(
            error_type=ERR_SKILLS_READ_ONLY,
            error_message="Knowledge-base tool scope does not match this request.",
            suggestion="Use the knowledge base selected for this request.",
            retryable=False,
        ),
        metadata=ResultMetadata(
            tool_name=spec.name,
            duration_ms=_now_ms() - start_ms,
            call_id=call_id,
        ),
    )
