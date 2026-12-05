"""Check the actual FastAPI request contract used by the reloaded browser."""
import json
from datetime import timedelta

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api import chat_routes, session_epoch
from src.agent import run_events


@pytest.fixture
def fixture(monkeypatch):
    sid, rid = "reload-session", "reload-run"
    user = {"anonymous": False, "api_key": "fixture-auth", "provider": "synthetic"}
    principal = chat_routes._verified_principal_id(user)
    creds = {
        "provider": "synthetic", "base_url": "https://model.example.invalid",
        "model": "fixture-model", "api_key": "never-store-secret",
    }
    snapshot = chat_routes.AgentRequestSnapshot(
        session_id=sid, business_session_id=sid, run_id=rid, principal_id=principal,
        session_delete_epoch="s1", memory_clear_epoch="m1",
    )
    request = chat_routes.ChatRequest(
        messages=[{"role": "user", "content": "synthetic prompt"}], session_id=sid,
        provider="synthetic", model="fixture-model", use_agent=True,
        tool_keys={"synthetic": "do-not-persist"}, attachments=[{"url": "do-not-persist"}],
    )
    record = chat_routes._persisted_run_request(request, snapshot, creds=creds)
    assert "tool_keys" not in record
    assert "attachments" not in record
    assert creds["api_key"] not in json.dumps(record)
    store = run_events.InMemoryRunStore()
    store.create_run({
        "id": rid, "session_id": sid, "status": run_events.RUN_STATUS_AWAITING_CONFIRMATION,
        "config_json": json.dumps({"principal_id": principal}),
    })
    row = {
        "id": "snapshot-1", "run_id": rid, "session_id": sid,
        "payload_json": json.dumps(record), "created_at": run_events.utc_now_iso(),
        "expires_at": (run_events.utc_now() + timedelta(hours=1)).isoformat(),
    }
    loaded = []

    def load(run_id):
        loaded.append(run_id)
        return row

    calls = []

    def authorize(run, current):
        if current.get("api_key") != "fixture-auth":
            raise HTTPException(status_code=403, detail="fixture owner guard")
        assert run["id"] == rid

    async def model_boundary(payload, resolved):
        calls.append((payload, resolved))
        # Stop at the external dependency boundary; do not send a model request
        # or let this test consume real approvals.
        raise HTTPException(status_code=418, detail="reached expected model setup")

    monkeypatch.setattr(chat_routes, "_AGENT_PATH_AVAILABLE", True)
    monkeypatch.setattr(chat_routes, "_resolve_run_store", lambda: store)
    monkeypatch.setattr(store, "get_latest_request_snapshot", load)
    monkeypatch.setattr(chat_routes, "authorize_run_session", authorize)
    monkeypatch.setattr(chat_routes, "_get_pending_request_snapshot", lambda _sid: snapshot)
    monkeypatch.setattr(session_epoch, "is_session_tombstoned", lambda _sid: False)
    monkeypatch.setattr(chat_routes, "read_session_delete_epoch", lambda _sid: "s1")
    monkeypatch.setattr(chat_routes, "read_memory_clear_epoch", lambda: "m1")
    monkeypatch.setattr(chat_routes, "_clamp_snapshot_to_agent_plan_mode", lambda value, _sid: value)
    monkeypatch.setattr(chat_routes, "_resolve_bound_workspace", lambda *_: None)
    monkeypatch.setattr(chat_routes, "_resolve_creds", lambda *_: creds)
    monkeypatch.setattr(chat_routes, "_resolve_reasoning_effort", model_boundary)
    api = FastAPI()
    api.include_router(chat_routes.router)
    api.dependency_overrides[chat_routes.current_user] = lambda: user
    return TestClient(api), row, creds, user, loaded, calls


def _post(client):
    return client.post("/api/agent-sandbox/resume", json={
        "run_id": "reload-run", "call_id": "explicit-approval", "decision": "allow",
    })


def test_reload_resume_uses_saved_request_before_model_setup(fixture):
    client, _, _, _, _, calls = fixture
    response = _post(client)
    assert response.status_code == 418, response.text
    (payload, credentials), = calls
    assert payload.session_id == "reload-session"
    assert payload.tool_keys == {}
    assert payload.attachments is None
    assert payload.messages[0].content == "synthetic prompt"
    assert credentials["model"] == "fixture-model"


def test_reload_resume_checks_owner_before_reading_request_snapshot(fixture):
    client, _, _, user, loaded, calls = fixture
    user["api_key"] = "different-owner"
    assert _post(client).status_code == 403
    assert loaded == calls == []


@pytest.mark.parametrize("change", ["epoch", "target", "wrong-session", "expired"])
def test_reload_resume_fails_closed_before_model_setup(fixture, change):
    client, row, creds, _, _, calls = fixture
    if change == "target":
        creds["base_url"] = "https://different-provider.example.invalid"
    elif change == "wrong-session":
        row["session_id"] = "unrelated-session"
    elif change == "expired":
        row["expires_at"] = (run_events.utc_now() - timedelta(hours=1)).isoformat()
    else:
        saved = json.loads(row["payload_json"])
        saved["_recovery_epochs"]["memory_clear"] = "old-epoch"
        row["payload_json"] = json.dumps(saved)
    response = _post(client)
    assert response.status_code == 409, response.text
    expected = "RESUME_PROVIDER_CHANGED" if change == "target" else "RESUME_SNAPSHOT_UNAVAILABLE"
    assert response.json()["detail"]["error"]["code"] == expected
    assert calls == []
