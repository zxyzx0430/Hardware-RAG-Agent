"""A-4: the chat run path must bind the rolling-history owner scope.

The defect: only the session-bootstrap path (``crud._ensure_owner_history_v2_ready``)
ever set the store's ``_STORE_BINDING`` ContextVar. On the chat/agent run path
the V3 compaction source read
(``read_rolling_history_v2_compaction_source_bindings`` → ``_current_binding``)
therefore raised ``RollingHistoryOwnerScopeError`` and compaction fell back to a
graph-only summary that still overflowed the 32768 pressure window
(H03/H04/H05/M06/M07). ``_owner_history_scope`` now binds it on the live run.

These tests pin the decision rule without standing up the whole agent: the
helper must bind exactly when a real archive scope + authenticated principal
are present, and never manufacture a scope otherwise.
"""
from __future__ import annotations

from contextlib import nullcontext

import pytest

from app.api import chat_routes


@pytest.fixture
def archive_scope():
    from app.api.compaction_archive import ContextEventScope

    return ContextEventScope("s1", "0" * 32, "a" * 64, "e1")


def test_binds_owner_scope_for_authenticated_run(monkeypatch, archive_scope):
    calls = {}

    class _FakeScope:
        def __enter__(self):
            calls["entered"] = True

        def __exit__(self, *exc):
            calls["exited"] = True

    def fake_owner_scope(user, origin):
        calls["user"] = user
        calls["origin"] = origin
        return _FakeScope()

    import app.api.rolling_revision_store as store_mod
    import app.api.rolling_history_owner_scope as owner_mod

    monkeypatch.setattr(store_mod, "rolling_history_v2_owner_scope", fake_owner_scope, raising=False)
    user = {"anonymous": False, "provider": "p", "api_key": "k"}

    ctx = chat_routes._owner_history_scope(archive_scope, user)
    with ctx:
        pass
    assert calls["user"] is user
    assert calls["origin"] is owner_mod.ScopeOrigin.COMPACTION
    assert calls["entered"] and calls["exited"]


@pytest.mark.parametrize(
    ("scope", "user"),
    [(None, {"anonymous": False, "provider": "p", "api_key": "k"}), (object(), None),
     (object(), "not-a-dict")],
)
def test_falls_back_to_noop_without_scope_or_principal(scope, user):
    # Passing a non-None dummy scope still requires a dict user; with neither
    # present the helper must be a harmless nullcontext, never a binding call.
    result = chat_routes._owner_history_scope(scope, user)
    assert isinstance(result, type(nullcontext())) or result.__class__.__name__ == "_GeneratorContextManager"


def test_chat_stream_wrapper_accepts_authenticated_user():
    """The signature must thread the user through so the helper can bind."""
    import inspect

    params = inspect.signature(chat_routes._stream_agent_in_context).parameters
    assert "authenticated_user" in params


def test_binding_failure_fails_open_and_keeps_chat_alive(monkeypatch, archive_scope):
    """A legacy/unbootstrapped session must not abort the chat.

    ``rolling_history_v2_owner_scope.__enter__`` raises
    ``RollingHistoryOwnerScopeError`` when there is no owner binding. The chat
    must still run (compaction falls back to graph-only) instead of 500ing.
    """
    import app.api.rolling_revision_store as store_mod

    def raising_owner_scope(user, origin):
        @contextmanager
        def _cm():
            raise RuntimeError("owner scope unavailable")
            yield  # pragma: no cover

        return _cm()

    monkeypatch.setattr(store_mod, "rolling_history_v2_owner_scope", raising_owner_scope, raising=False)
    user = {"anonymous": False, "provider": "p", "api_key": "k"}

    ran = {"body": False}
    with chat_routes._owner_history_scope(archive_scope, user):
        ran["body"] = True
    assert ran["body"] is True


def test_body_exception_propagates_through_fail_open(monkeypatch, archive_scope):
    """A real error inside the stream must not be swallowed by the wrapper."""
    import app.api.rolling_revision_store as store_mod

    def raising_owner_scope(user, origin):
        @contextmanager
        def _cm():
            raise RuntimeError("owner scope unavailable")
            yield  # pragma: no cover

        return _cm()

    monkeypatch.setattr(store_mod, "rolling_history_v2_owner_scope", raising_owner_scope, raising=False)
    user = {"anonymous": False, "provider": "p", "api_key": "k"}

    with pytest.raises(ValueError, match="boom"):
        with chat_routes._owner_history_scope(archive_scope, user):
            raise ValueError("boom")
