"""Opt-in, bounded diagnostics for loopback evaluation HTTP conflicts."""

import json
import logging
import os

from starlette.types import ASGIApp, Message, Receive, Scope, Send


_LOGGER = logging.getLogger(__name__)
_MAX_BODY_BYTES = 4096
# Never trust a misshapen or arbitrary identifier as safe text to log.
_KNOWN_CODES = frozenset({
    "CHANGE_REVIEW_CONFLICT", "CHANGE_REVERT_FAILED", "CONFLICT", "EXPLORER_ALREADY_EXISTS",
    "HITL_CONFIRMATION_STALE", "HITL_REQUEST_PRINCIPAL_MISMATCH",
    "HITL_REQUEST_SNAPSHOT_UNAVAILABLE", "HITL_WRITER_BUSY", "MCP_CONFIRMATION_STALE",
    "MESSAGE_CONFLICT", "MESSAGE_ID_IN_USE", "PLAN_MODE_CONFLICT", "PLAN_NOT_APPROVED",
    "PLAN_NOT_PENDING", "PLAN_SUPERSEDED",
    "PROVIDER_REQUIRED", "RESTORE_CONFLICT", "RESUME_NEEDS_REVIEW", "RESUME_REQUIRES_DECISION",
    "RESUME_SNAPSHOT_UNAVAILABLE", "RUN_NOT_ACTIVE", "RUN_NOT_AWAITING_CONFIRMATION",
    "RUN_NOT_INTERRUPTED", "RUN_RESUME_CONFLICT", "RUN_RESUME_IN_PROGRESS",
    "RUN_SESSION_MISMATCH", "SESSION_INCARNATION_CONFLICT", "SNAPSHOT_STALE",
    "VERSION_CONFLICT", "WORKSPACE_NOT_AUTHORIZED", "duplicate_config",
})
_KNOWN_STATUSES = frozenset({
    "awaiting_confirmation", "cancelled", "completed", "failed", "interrupted",
    "pending", "queued", "running",
})


def enabled_for_evaluation() -> bool:
    return os.getenv("PINPROOF_EVAL_LOG_409") == "1"


def _redact_envelope(value: object, depth: int = 0) -> dict | str:
    if not isinstance(value, dict) or depth > 2:
        return "[redacted]"
    redacted: dict = {}
    for name in ("success", "retryable"):
        if isinstance(value.get(name), bool):
            redacted[name] = value[name]
    for name, allowed in (("code", _KNOWN_CODES), ("status", _KNOWN_STATUSES)):
        if name in value:
            field = value[name]
            redacted[name] = field if isinstance(field, str) and field in allowed else "[redacted]"
    for name in ("message", "resume"):
        if name in value:
            redacted[name] = "[redacted]"
    for name in ("detail", "error"):
        if name in value:
            redacted[name] = _redact_envelope(value[name], depth + 1)
    return redacted


class EvaluationConflictDiagnosticsMiddleware:
    """Tee a small JSON 409 body without delaying or changing response chunks."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        client = scope.get("client")
        if scope["type"] != "http" or not client or client[0] not in {"127.0.0.1", "::1"}:
            await self.app(scope, receive, send)
            return

        conflict = False
        json_body = False
        oversized = False
        buffer = bytearray()

        async def observe(message: Message) -> None:
            nonlocal conflict, json_body, oversized
            message_type = message["type"]
            if message_type == "http.response.start":
                conflict = message["status"] == 409
                if conflict:
                    headers = dict(message.get("headers", []))
                    media_type = headers.get(b"content-type", b"").partition(b";")[0].strip().lower()
                    json_body = media_type == b"application/json" and (
                        headers.get(b"content-encoding", b"identity").strip().lower() == b"identity"
                    )
            await send(message)
            if not conflict or message_type != "http.response.body":
                return
            if json_body and not oversized:
                body = message.get("body", b"")
                if len(buffer) + len(body) <= _MAX_BODY_BYTES:
                    buffer.extend(body)
                else:
                    oversized = True
                    buffer.clear()
            if not message.get("more_body", False):
                redacted: dict | str = "[non-JSON body omitted]"
                if oversized:
                    redacted = "[large body omitted]"
                elif json_body:
                    try:
                        redacted = _redact_envelope(json.loads(buffer))
                    except (ValueError, RecursionError):
                        redacted = "[invalid JSON body omitted]"
                    finally:
                        buffer.clear()
                # Log the static route template, not paths, headers or query data.
                route = getattr(scope.get("route"), "path", "<unknown>")
                _LOGGER.info("eval_http_conflict status=409 route=%s body=%s", route, json.dumps(redacted))

        await self.app(scope, receive, observe)
