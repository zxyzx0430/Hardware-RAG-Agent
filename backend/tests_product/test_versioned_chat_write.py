"""Owner-authenticated SQLite CRUD plus server context assembly for active turns."""
from contextlib import contextmanager
from types import SimpleNamespace
import sqlite3

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.api import context_history, crud, rolling_history_owner_scope
from app.api.dependencies import current_user_optional
from app.db import database


def test_opt_in_write_before_model_and_exact_immutable_terminal(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'history.db'}",
        connect_args={"check_same_thread": False},
    )
    @event.listens_for(engine, "connect")
    def enable_foreign_keys(conn, _record):
        conn.execute("PRAGMA foreign_keys=ON")

    sessions = sessionmaker(autoflush=False, bind=engine)
    monkeypatch.setattr(database, "engine", engine)
    database.init_db()  # Includes production FTS5/index triggers, not just ORM tables.
    monkeypatch.setattr(crud, "read_session_delete_epoch", lambda _sid: "")
    monkeypatch.setattr(rolling_history_owner_scope, "engine", engine)

    @contextmanager
    def context_db():
        with sessions() as session:
            yield session

    def get_db():
        with sessions() as session:
            yield session

    monkeypatch.setattr(context_history, "get_db_ctx", context_db)
    owner = {"anonymous": False, "provider": "fixture", "api_key": "synthetic-owner"}
    app = FastAPI()
    app.include_router(crud.db_router)
    app.dependency_overrides[database.get_db] = get_db
    app.dependency_overrides[current_user_optional] = lambda: owner
    client = TestClient(app)
    sid = "opt-in-versioned"
    root = f"/api/sessions/{sid}"
    assert client.post("/api/sessions", json={"id": sid}).status_code == 200
    # Ordinary sessions are observed without initializing versioned storage.
    for _ in range(2):
        assert client.get(root + "/history-mode?bootstrap_empty=false").json()["data"] == {
            "session_id": sid, "mode": "legacy", "server_history": True,
        }
    opted = client.get(root + "/history-mode").json()["data"]
    assert opted["mode"] == "owner_v1"
    assert client.get(root + "/history-mode?bootstrap_empty=false").json()["data"] == opted

    def append(id, role, content):
        return client.post(root + "/messages/append-v1", json={
            "id": id, "expected_incarnation_id": opted["incarnation_id"],
            "role": role, "content": content,
        })

    first = append("turn-user", "user", "Save sample.")
    assert first.status_code == 200, first.text
    assert append("turn-user", "user", "Save sample.").json()["data"]["status"] == "already_saved"
    before_resume = client.get(root + "/messages").json()["data"]["messages"]
    assert [row["id"] for row in before_resume] == ["turn-user"]
    assembled = context_history.assemble_server_history(
        sid, owner,
        [
            SimpleNamespace(role="system", content="Quote for this request."),
            SimpleNamespace(role="user", content="Save sample.", message_id="turn-user"),
        ],
        normalize_content=lambda value: value,
    )
    assert assembled is not None
    assert assembled.messages == (
        {"role": "system", "content": "Quote for this request."},
        {"role": "user", "content": "Save sample."},
    )
    assert assembled.source_message_ids == (None, "turn-user")

    after_resume = append("turn-assistant", "assistant", "Sample saved.")
    assert after_resume.status_code == 200, after_resume.text
    assert append("turn-assistant", "assistant", "Sample saved.").json()["data"]["status"] == "already_saved"
    assert append("turn-assistant", "assistant", "Different snapshot.").status_code == 409
    final = client.get(root + "/messages").json()["data"]["messages"]
    assert [row["id"] for row in final] == ["turn-user", "turn-assistant"]
    with engine.connect() as conn:
        indexed = conn.exec_driver_sql(
            "SELECT m.id FROM messages_fts AS f JOIN messages AS m ON m.rowid = f.rowid "
            "WHERE messages_fts MATCH ? ORDER BY m.seq",
            ("sample",),
        ).scalars().all()
    assert indexed == ["turn-user", "turn-assistant"]
    # Other authenticated SQL still cannot ask the handle to run a PRAGMA.
    def pragma_attempt(handle, _scope):
        return handle.execute("PRAGMA main.data_version")

    with pytest.raises(rolling_history_owner_scope.RollingHistoryOwnerScopeError):
        rolling_history_owner_scope.run_chat_append_owner_write_operation(
            owner, sid, opted["incarnation_id"], pragma_attempt,
        )

    # This static capability cannot target a different session, independent
    # of SQLite statement caching and even for the same authenticated owner.
    def wrong_session_attempt(handle, _scope):
        return handle.execute(rolling_history_owner_scope.CHAT_APPEND_INSERT_MESSAGE_SQL, (
            "unrelated-probe", "different-session", "user", "Not indexed.",
            "[]", "[]", "null", "different-session", "2026-01-01T00:00:00",
        ))

    with pytest.raises(rolling_history_owner_scope.RollingHistoryOwnerScopeError):
        rolling_history_owner_scope.run_chat_append_owner_write_operation(
            owner, sid, opted["incarnation_id"], wrong_session_attempt,
        )
    assert [row["id"] for row in client.get(root + "/messages").json()["data"]["messages"]] == [
        "turn-user", "turn-assistant",
    ]

    # Creating/populating an ordinary authenticated legacy conversation does not
    # migrate it over the top of its existing writes.
    legacy = "/api/sessions/legacy-populated"
    assert client.post("/api/sessions", json={"id": "legacy-populated"}).status_code == 200
    assert client.post(legacy + "/messages", json={"id": "old-msg", "role": "user", "content": "Old path."}).status_code == 200
    assert client.get(legacy + "/history-mode").json()["data"]["mode"] == "legacy"
    engine.dispose()


def test_fts_authorizer_exception_is_exact_and_temporary():
    make = rolling_history_owner_scope._sqlite_authorizer
    write = rolling_history_owner_scope.OperationMode.WRITE
    args = (sqlite3.SQLITE_PRAGMA, "data_version", None, "main", None)
    in_insert = False
    authorizer = make(write, chat_append_fts_insert_active=lambda: in_insert)
    assert authorizer(*args) == sqlite3.SQLITE_DENY
    in_insert = True
    assert authorizer(*args) == sqlite3.SQLITE_OK
    assert authorizer(sqlite3.SQLITE_PRAGMA, "data_version", None, "temp", None) == sqlite3.SQLITE_DENY
    assert authorizer(sqlite3.SQLITE_PRAGMA, "data_version", "1", "main", None) == sqlite3.SQLITE_DENY
    assert authorizer(sqlite3.SQLITE_PRAGMA, "foreign_keys", None, "main", None) == sqlite3.SQLITE_DENY
    assert authorizer(sqlite3.SQLITE_PRAGMA, "data_version", None, "main", "other_trigger") == sqlite3.SQLITE_DENY
    assert make(write)(*args) == sqlite3.SQLITE_DENY
    in_insert = False
    assert authorizer(*args) == sqlite3.SQLITE_DENY
