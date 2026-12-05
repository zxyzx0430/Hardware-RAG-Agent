"""Prospective, owner-bound invocation evidence from successful local dispatches.

These records are independent of V1 result-only observations. The lifetime
fence is the authenticated session owner, incarnation and delete epoch. A
reference identifies historical data, never permission to repeat a tool.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import base64
import hashlib
import json
import logging
import re
from typing import Any

from sqlalchemy import text

from app.api.common import get_db_ctx
from app.api.tool_observations import (
    TOOL_OBSERVATION_SETTINGS_PREFIX,
    ToolObservationScope,
    _CALL_ID_PATTERN,
    _CREDENTIAL_PATTERN,
    _REFERENCE_PATTERN,
    _canonical_json,
    _normalize_generic_result,
    _scope_epoch_is_current,
    _valid_scope,
)
from app.db.models import SessionIncarnation, SessionOwnerBinding, Settings

logger = logging.getLogger(__name__)
_PREFIX = f"{TOOL_OBSERVATION_SETTINGS_PREFIX}:invocation:v2:"
_ID = re.compile(r"[0-9a-f]{32}\Z")
_RUN_ID = re.compile(r"r_[0-9a-f]{32}\Z")
_EXTRA_SECRET = re.compile(
    r"(?i)github_pat_[a-z0-9_]+|\bgh[pousr]_[a-z0-9]+|\bAKIA[A-Z0-9]{16}\b|"
    r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{8,}\.|"
    r"(?:^|[/\\_.-])(?:password|passphrase|token|secrets?)(?:[/\\_.-]|$)"
)

_SUSPECT_TEXT = re.compile(
    r"""(?ix)
      ["']?(?:api[-_ ]?key|private[-_ ]?key|password|passphrase|secret|token|authorization|credential)["']?
      \s*[:=]\s*["']?[^\s,"'}]+
    | [A-Za-z0-9_+=-]{40,}
    """
)
_ARG_FIELDS = {
    "read_file": {"path": str, "offset": int, "limit": int},
    "list_files": {"path": str, "max_depth": int, "include_ignored": bool},
    "glob": {"pattern": str, "path": str, "max_results": int, "include_ignored": bool},
}
_REQUIRED_FIELDS = {"read_file": {"path"}, "list_files": set(), "glob": {"pattern"}}
_MAX_ARGS_BYTES = 4 * 1024
_MAX_RESULT_BYTES = 64 * 1024
_MAX_RECORD_BYTES = _MAX_ARGS_BYTES + _MAX_RESULT_BYTES + 1024
_MAX_SESSION_ROWS = 48
_MAX_TOTAL_ROWS = 512
_METADATA_KEYS = (
    "schema_version", "reference", "tool_name", "call_id", "run_id", "request_id",
    "created_at", "args_sha256", "result_sha256", "body_bytes",
)
_ROW_KEYS = frozenset((*_METADATA_KEYS, "args_json", "result_json"))


@dataclass(frozen=True)
class _Capture:
    scope: ToolObservationScope
    incarnation: str = field(repr=False)
    run_id: str
    call_id: str
    tool_name: str
    args_json: str = field(repr=False)


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _session_prefix(session_id: str) -> str:
    return f"{_PREFIX}{_hash(session_id.encode('utf-8'))}:"


def _owner_prefix(scope: ToolObservationScope, incarnation: str) -> str:
    return f"{_session_prefix(scope.session_id)}{scope.principal_id}:{incarnation}:{scope.session_delete_epoch}:"


def _reference(
    scope: ToolObservationScope, incarnation: str, run_id: str, request_id: str,
    call_id: str, tool_name: str,
) -> str:
    raw = _canonical_json((
        scope.principal_id, scope.session_id, incarnation, scope.session_delete_epoch,
        run_id, request_id, call_id, tool_name,
    )).encode("utf-8")
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode("ascii")


def _live_incarnation(db, scope: ToolObservationScope) -> str | None:
    if type(scope) is not ToolObservationScope or not _valid_scope(scope):
        return None
    if not _scope_epoch_is_current(db, Settings, scope):
        return None
    binding = db.get(SessionOwnerBinding, scope.session_id)
    if binding is None or binding.owner_principal_hash != scope.principal_id:
        return None
    incarnation = binding.incarnation_id
    if type(incarnation) is not str or not _ID.fullmatch(incarnation):
        return None
    lifecycle = db.get(SessionIncarnation, incarnation)
    if lifecycle is None or lifecycle.retired_at is not None:
        return None
    return incarnation


def _safe_args(tool_name: str, args: Any) -> str | None:
    fields = _ARG_FIELDS.get(tool_name)
    if fields is None or type(args) is not dict or not _REQUIRED_FIELDS[tool_name] <= args.keys():
        return None
    for name, value in args.items():
        if type(value) is not fields.get(name):
            return None
        if type(value) is str and (
            not value or len(value) > 1024 or not value.isprintable()
            or _CREDENTIAL_PATTERN.search(value) or _EXTRA_SECRET.search(value)
            or _SUSPECT_TEXT.search(value)
        ):
            return None
    if args.get("include_ignored") is True:
        return None
    serialized = _canonical_json(args)
    return serialized if len(serialized.encode("utf-8")) <= _MAX_ARGS_BYTES else None


def _bound_dispatch_scope(ctx: Any) -> ToolObservationScope | None:
    from src.agent.request_context import active_tool_context
    from src.agent.writer_bridge import current_request_identity, current_scope

    if active_tool_context() is not ctx:
        return None
    scope = getattr(ctx, "tool_observation_scope", None)
    identity = current_request_identity(required=False)
    if (
        type(scope) is not ToolObservationScope or not _valid_scope(scope) or identity is None
        or identity.business_session_id != scope.session_id
        or identity.request_id != scope.request_id
        or identity.session_delete_epoch != scope.session_delete_epoch
        or getattr(ctx, "session_id", None) != scope.session_id
    ):
        return None
    return scope if current_scope().epoch == scope.session_delete_epoch else None


def capture_invocation(ctx: Any, spec: Any, call_id: str, args: dict) -> _Capture | None:
    """Snapshot original, schema-validated args after ready-to-dispatch gates."""
    from src.agent.path_guard import validate_path

    run_id = getattr(ctx, "run_id", None)
    tool_name = spec.name
    if (
        tool_name not in _ARG_FIELDS or spec.mcp_info is not None
        or type(run_id) is not str or not _RUN_ID.fullmatch(run_id)
        or type(call_id) is not str or not _CALL_ID_PATTERN.fullmatch(call_id)
    ):
        return None
    try:
        from src.agent.tools.groups.file_ops import GlobTool, ListFilesTool, ReadFileTool

        if type(spec) is not {"read_file": ReadFileTool, "list_files": ListFilesTool, "glob": GlobTool}[tool_name]:
            return None
        scope = _bound_dispatch_scope(ctx)
        original = _safe_args(tool_name, args)
        if scope is None or original is None or not validate_path(args.get("path", "."), False)[0]:
            return None
        with get_db_ctx() as db:
            incarnation = _live_incarnation(db, scope)
        if incarnation is None:
            return None
        return _Capture(scope, incarnation, run_id, call_id, tool_name, original)
    except Exception:
        logger.warning("tool invocation archive capture unavailable")
        return None


def _safe_result(envelope: dict, tool_name: str, call_id: str) -> tuple[str, bytes] | None:
    if type(envelope) is not dict or type(envelope.get("metadata")) is not dict:
        return None
    # Current local-tool envelope includes two retrieval-only, null fields
    # unknown to the older validator. Accept only their null form and preserve
    # the original metadata bytes in the new archive.
    metadata = envelope["metadata"]
    extension = {"reranker", "retrieval_timing"}
    if any(metadata.get(key) is not None for key in extension):
        return None
    core = {**envelope, "metadata": {k: v for k, v in metadata.items() if k not in extension}}
    if _normalize_generic_result(core) is None:
        return None
    result_json = _canonical_json(envelope)
    result_bytes = result_json.encode("utf-8")
    if (
        envelope["success"] is not True
        or envelope["metadata"]["tool_name"] != tool_name
        or envelope["metadata"]["call_id"] != call_id
        or len(result_bytes) > _MAX_RESULT_BYTES
        or _EXTRA_SECRET.search(result_json)
        or _SUSPECT_TEXT.search(envelope["output"])
    ):
        return None
    return result_json, result_bytes


def _decode(
    scope: ToolObservationScope, incarnation: str, reference: str, value: str,
) -> dict[str, Any] | None:
    if type(value) is not str or len(value.encode("utf-8")) > _MAX_RECORD_BYTES:
        return None
    row = json.loads(value)
    if (
        type(row) is not dict or row.keys() != _ROW_KEYS
        or _canonical_json(row) != value
        or type(row["schema_version"]) is not int or row["schema_version"] != 2
        or row["reference"] != reference
        or type(row["run_id"]) is not str or not _RUN_ID.fullmatch(row["run_id"])
        or type(row["request_id"]) is not str or not _ID.fullmatch(row["request_id"])
        or type(row["call_id"]) is not str or not _CALL_ID_PATTERN.fullmatch(row["call_id"])
        or type(row["tool_name"]) is not str or row["tool_name"] not in _ARG_FIELDS
        or _reference(scope, incarnation, row["run_id"], row["request_id"],
                      row["call_id"], row["tool_name"]) != reference
        or type(row["args_json"]) is not str or type(row["result_json"]) is not str
        or type(row["created_at"]) is not str or len(row["created_at"]) > 40
    ):
        return None
    args, result = json.loads(row["args_json"]), json.loads(row["result_json"])
    args_json = _safe_args(row["tool_name"], args)
    normalized = _safe_result(result, row["tool_name"], row["call_id"])
    if (
        args_json is None or args_json != row["args_json"]
        or _hash(args_json.encode("utf-8")) != row["args_sha256"]
        or normalized is None or normalized[0] != row["result_json"]
        or type(row["body_bytes"]) is not int or len(normalized[1]) != row["body_bytes"]
        or _hash(normalized[1]) != row["result_sha256"]
    ):
        return None
    return {**{key: row[key] for key in _METADATA_KEYS}, "args": args, "envelope": result}


def archive_dispatched_invocation(capture: _Capture | None, ctx: Any, envelope: Any) -> str | None:
    """Commit/read back successful execution evidence; no retry of the action."""
    if capture is None:
        return None
    try:
        scope = _bound_dispatch_scope(ctx)
        if scope != capture.scope or ctx.run_id != capture.run_id:
            return None
        normalized = _safe_result(envelope.model_dump(mode="json"), capture.tool_name, capture.call_id)
        if normalized is None:
            return None
        result_json, result_bytes = normalized
        reference = _reference(scope, capture.incarnation, capture.run_id,
                               scope.request_id, capture.call_id, capture.tool_name)
        key = _owner_prefix(scope, capture.incarnation) + reference
        now = datetime.now(timezone.utc)
        row = {
            "schema_version": 2, "reference": reference, "created_at": now.isoformat(),
            "tool_name": capture.tool_name, "call_id": capture.call_id, "run_id": capture.run_id,
            "request_id": scope.request_id, "args_json": capture.args_json,
            "args_sha256": _hash(capture.args_json.encode("utf-8")), "result_json": result_json,
            "result_sha256": _hash(result_bytes), "body_bytes": len(result_bytes),
        }
        value = _canonical_json(row)
        if len(value.encode("utf-8")) > _MAX_RECORD_BYTES:
            return None
        with get_db_ctx() as db:
            if db.get_bind().dialect.name != "sqlite":
                return None
            db.execute(text("BEGIN IMMEDIATE"))
            if _live_incarnation(db, scope) != capture.incarnation:
                return None
            previous = db.get(Settings, key)
            if previous is None:
                counts = db.query(Settings.key)
                if (
                    counts.filter(Settings.key.startswith(_PREFIX, autoescape=True)).count() >= _MAX_TOTAL_ROWS
                    or counts.filter(Settings.key.startswith(_session_prefix(scope.session_id), autoescape=True)).count() >= _MAX_SESSION_ROWS
                ):
                    return None
                db.add(Settings(key=key, value=value, updated_at=now))
            else:
                prior = _decode(scope, capture.incarnation, reference, previous.value)
                if prior is None or prior["args_sha256"] != row["args_sha256"] or prior["result_sha256"] != row["result_sha256"]:
                    return None
        committed = read_archived_invocation(scope, reference)
        if committed is not None and all(committed[item] == row[item] for item in ("args_sha256", "result_sha256")):
            return reference
    except Exception:
        logger.warning("tool invocation archive write unavailable")
    return None


def read_archived_invocation(scope: ToolObservationScope, reference: str) -> dict[str, Any] | None:
    """Read same-owner evidence through the current trusted host scope."""
    if type(reference) is not str or not _REFERENCE_PATTERN.fullmatch(reference):
        return None
    try:
        with get_db_ctx() as db:
            if db.get_bind().dialect.name != "sqlite":
                return None
            db.execute(text("BEGIN"))
            incarnation = _live_incarnation(db, scope)
            if incarnation is None:
                return None
            row = db.get(Settings, _owner_prefix(scope, incarnation) + reference)
            return _decode(scope, incarnation, reference, row.value) if row is not None else None
    except Exception:
        logger.warning("tool invocation archive read unavailable")
        return None


def list_archived_invocations(scope: ToolObservationScope, limit: int = 12) -> list[dict[str, Any]]:
    """Return a bounded metadata-only index; never include args or tool output."""
    if type(limit) is not int or not 1 <= limit <= _MAX_SESSION_ROWS:
        return []
    try:
        with get_db_ctx() as db:
            if db.get_bind().dialect.name != "sqlite":
                return []
            db.execute(text("BEGIN"))
            incarnation = _live_incarnation(db, scope)
            if incarnation is None:
                return []
            prefix = _owner_prefix(scope, incarnation)
            rows = db.query(Settings.key, Settings.value).filter(
                Settings.key.startswith(prefix, autoescape=True),
            ).order_by(Settings.updated_at.desc(), Settings.key).limit(limit).all()
            output = []
            for key, value in rows:
                reference = key[len(prefix):]
                if _REFERENCE_PATTERN.fullmatch(reference) is None:
                    continue
                item = _decode(scope, incarnation, reference, value)
                if item is not None:
                    output.append({field: item[field] for field in _METADATA_KEYS})
            return output
    except Exception:
        logger.warning("tool invocation archive index unavailable")
        return []


def purge_session_invocations(db: Any, session_id: str) -> int:
    """Delete invocation rows in the same host transaction as session deletion."""
    return db.query(Settings).filter(
        Settings.key.startswith(_session_prefix(session_id), autoescape=True),
    ).delete(synchronize_session=False)
