"""Bounded opaque owner positions over the verified immutable V2 history store.

Positions are short-lived in this process and hold no authority. Every use
rebinds the live TOOL owner and rechecks the branch selection and native
owner/source/lineage fences before exposing an identity-free projection.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import secrets
from threading import Lock
import time

from app.api import rolling_revision_store as revisions
from app.api.rolling_history import RollingHistoryBodyChunkCursor, RollingHistoryV2EventLocator
from app.api.rolling_history_owner_reader import (
    RollingHistoryOwnerLocatorChunk,
    RollingHistoryOwnerLocatorEvent,
    RollingHistoryOwnerLocatorPage,
    RollingHistoryOwnerReaderUnavailable,
)
from app.api.rolling_history_owner_scope import (
    RollingHistoryOwnerIdentity,
    ScopeOrigin,
    get_rolling_history_owner_identity,
)


_TTL = 900
_MAX_POSITIONS = 4096
_MAX_VERIFIED_EVENTS_PER_CALL = 16
_LOCK = Lock()
_POSITIONS: OrderedDict[str, _Position] = OrderedDict()


@dataclass(frozen=True)
class _Snapshot:
    namespace: str
    selection: revisions.RollingHistoryV2ActiveBranchPointer
    pin: revisions.RollingHistoryV2LocatorPagePin
    expires: float


@dataclass(frozen=True)
class _Position:
    kind: str
    snapshot: _Snapshot
    root: str
    page: revisions.RollingHistoryV2LocatorPageCursor | None = None
    index: int = 0
    ordinal: int = 0
    locator: RollingHistoryV2EventLocator | None = None
    event_token: str | None = None
    cursor: RollingHistoryBodyChunkCursor | None = None
    offset: int = 0


def _unavailable() -> RollingHistoryOwnerReaderUnavailable:
    return RollingHistoryOwnerReaderUnavailable("Owner rolling history is unavailable.")


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _publish(*entries: tuple[str, _Position]) -> None:
    now = time.monotonic()
    with _LOCK:
        if any(pos.snapshot.expires <= now for _, pos in entries):
            raise _unavailable()
        if len({key for key, _ in entries}) != len(entries) or any(
            key in _POSITIONS for key, _ in entries
        ):
            raise _unavailable()
        _POSITIONS.update(entries)
        while len(_POSITIONS) > _MAX_POSITIONS:
            _POSITIONS.popitem(last=False)


def find_position(token: str) -> _Position | None:
    """Return only server-owned state; scope/expiry checks still occur at use."""
    if type(token) is not str or len(token) != 43:
        return None
    with _LOCK:
        pos = _POSITIONS.get(token)
        if pos is not None:
            if pos.snapshot.expires <= time.monotonic():
                raise _unavailable()
            _POSITIONS.move_to_end(token)
        return pos


@contextmanager
def _owner(user: dict | None, expected: RollingHistoryOwnerIdentity):
    try:
        with revisions.rolling_history_v2_owner_scope(user, ScopeOrigin.TOOL):
            identity = get_rolling_history_owner_identity()
            if identity != expected:
                raise _unavailable()
            yield identity
    except Exception:
        raise _unavailable() from None


def _selection() -> revisions.RollingHistoryV2ActiveBranchPointer:
    result = revisions.read_rolling_history_v2_active_branch_pointer()
    if result.outcome != "readback_confirmed" or result.pointer is None:
        raise _unavailable()
    return result.pointer


def _verify(snapshot: _Snapshot, identity: RollingHistoryOwnerIdentity) -> None:
    if (snapshot.namespace != identity.canonical_namespace_digest
            or snapshot.expires <= time.monotonic()
            or _selection() != snapshot.selection):
        raise _unavailable()


def open_snapshot(
    user: dict | None, identity: RollingHistoryOwnerIdentity,
    token: str | None = None, position: _Position | None = None,
) -> str | None:
    with _owner(user, identity) as current:
        if token is not None:
            if position is None or position.kind != "root" or position.root != token:
                raise _unavailable()
            snapshot = position.snapshot
            _verify(snapshot, current)
            revisions.read_rolling_history_v2_locator_page(pin=snapshot.pin)
            _verify(snapshot, current)
            return token
        selection = _selection()
        if selection.state == "unset":
            # The unchanged legacy adapter separately refuses any V2 residue.
            return None
        if selection.state != "active" or selection.branch_id is None:
            raise _unavailable()
        page = revisions.read_rolling_history_v2_locator_page(selection.branch_id)
        snapshot = _Snapshot(
            current.canonical_namespace_digest, selection, page.pin,
            time.monotonic() + _TTL,
        )
        _verify(snapshot, current)
        token = _new_token()
        _publish((token, _Position("root", snapshot, token)))
        return token


def _metadata(position: _Position, locator: RollingHistoryV2EventLocator):
    return revisions.read_rolling_history_v2_locator_metadata(
        pin=position.snapshot.pin, page_index=position.index, locator=locator,
    )


def read_page(
    user: dict | None, identity: RollingHistoryOwnerIdentity, position: _Position,
    *, limit: int,
) -> RollingHistoryOwnerLocatorPage:
    if position.kind not in ("root", "page") or type(limit) is not int or not 1 <= limit <= 100:
        raise _unavailable()
    snapshot = position.snapshot
    with _owner(user, identity) as current:
        _verify(snapshot, current)
        page = revisions.read_rolling_history_v2_locator_page(
            pin=snapshot.pin, cursor=position.page,
        )
        if page.page_index != position.index or position.ordinal > len(page.locators):
            raise _unavailable()
        end = min(position.ordinal + min(limit, _MAX_VERIFIED_EVENTS_PER_CALL), len(page.locators))
        staged = []
        events = []
        for locator in page.locators[position.ordinal:end]:
            meta = _metadata(position, locator)
            token = _new_token()
            staged.append((token, _Position(
                "event", snapshot, position.root, position.page, position.index, locator=locator,
            )))
            events.append(RollingHistoryOwnerLocatorEvent(
                token, meta.event_type, meta.body_utf8_byte_length, bool(meta.attachments),
                _skill_status(meta.event_type),
            ))
        next_token = None
        if end < len(page.locators):
            next_pos = _Position("page", snapshot, position.root, position.page, position.index, end)
        elif page.next_cursor is not None:
            next_pos = _Position("page", snapshot, position.root, page.next_cursor, position.index + 1)
        else:
            next_pos = None
        if next_pos is not None:
            next_token = _new_token()
            staged.append((next_token, next_pos))
        _verify(snapshot, current)
        _publish(*staged)
        return RollingHistoryOwnerLocatorPage(
            position.root, tuple(events), next_token, page.index.locator_count, page.head.head_sha256,
        )


def _skill_status(event_type: str):
    # V2 body metadata does not assert original Skill provenance.
    return "unknown" if event_type in ("skill_instruction", "skill_resource") else "not_applicable"


def read_chunk(
    user: dict | None, identity: RollingHistoryOwnerIdentity, event_token: str, position: _Position,
    *, continuation: _Position | None, byte_budget: int,
) -> RollingHistoryOwnerLocatorChunk:
    locator = position.locator
    if (position.kind != "event" or locator is None
            or type(byte_budget) is not int or not 4 <= byte_budget <= 65536):
        raise _unavailable()
    if continuation is not None and (
        continuation.kind != "chunk" or continuation.event_token != event_token
        or continuation.locator != locator or continuation.snapshot != position.snapshot
    ):
        raise _unavailable()
    snapshot = position.snapshot
    with _owner(user, identity) as current:
        _verify(snapshot, current)
        meta = _metadata(position, locator)
        cursor = continuation.cursor if continuation is not None else None
        offset = continuation.offset if continuation is not None else 0
        chunk = revisions.read_rolling_history_v2_event_body_chunk(
            pin=snapshot.pin, page_index=position.index, locator=locator, cursor=cursor,
        )
        if chunk is None:
            if offset != 0 or cursor is not None or meta.body_utf8_byte_length != 0:
                raise _unavailable()
            fragment, end, complete, next_input_cursor = "", 0, True, None
        else:
            if (chunk.body_manifest_sha256 != meta.body_manifest_sha256
                    or chunk.text_sha256 != meta.text_sha256
                    or chunk.event_chain_sha256 != meta.event_chain_sha256
                    or not chunk.start_offset <= offset < chunk.end_offset <= meta.body_utf8_byte_length
                    or len(chunk.content_bytes) != chunk.end_offset - chunk.start_offset):
                raise _unavailable()
            raw = chunk.content_bytes[offset - chunk.start_offset:]
            if not raw or raw[0] & 0xC0 == 0x80:
                raise _unavailable()
            # Storage boundaries are byte-aligned, not necessarily UTF-8
            # aligned. Verify one following physical chunk only if needed to
            # finish the code point which crosses that boundary.
            if len(raw) <= byte_budget and chunk.next_cursor is not None:
                try:
                    raw.decode("utf-8", errors="strict")
                except UnicodeDecodeError as exc:
                    if exc.reason != "unexpected end of data":
                        raise _unavailable() from None
                    follow = revisions.read_rolling_history_v2_event_body_chunk(
                        pin=snapshot.pin, page_index=position.index, locator=locator,
                        cursor=chunk.next_cursor,
                    )
                    if (follow is None
                            or follow.body_manifest_sha256 != meta.body_manifest_sha256
                            or follow.text_sha256 != meta.text_sha256
                            or follow.start_offset != chunk.end_offset):
                        raise _unavailable()
                    count = 0
                    for byte in follow.content_bytes[:3]:
                        if byte & 0xC0 != 0x80:
                            break
                        count += 1
                    raw += follow.content_bytes[:count]
                    raw.decode("utf-8", errors="strict")
            bounded_end = min(byte_budget, len(raw))
            while bounded_end < len(raw) and raw[bounded_end] & 0xC0 == 0x80:
                bounded_end -= 1
            fragment = raw[:bounded_end].decode("utf-8", errors="strict")
            end = offset + len(fragment.encode("utf-8"))
            complete = end == meta.body_utf8_byte_length
            if (end <= offset or end > meta.body_utf8_byte_length
                    or not complete and end >= chunk.end_offset and chunk.next_cursor is None):
                raise _unavailable()
            next_input_cursor = cursor if end < chunk.end_offset else chunk.next_cursor
        _verify(snapshot, current)
        next_token = None
        if not complete:
            next_token = _new_token()
            _publish((next_token, _Position(
                "chunk", snapshot, position.root, position.page, position.index, locator=locator,
                event_token=event_token, cursor=next_input_cursor, offset=end,
            )))
        return RollingHistoryOwnerLocatorChunk(
            event_token, meta.event_type, fragment, offset, end, meta.body_utf8_byte_length,
            complete, next_token, _skill_status(meta.event_type), bool(meta.attachments),
        )
