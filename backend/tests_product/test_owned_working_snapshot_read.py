"""Working snapshot read shares the owner and epoch fences of the host write."""
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.compaction_archive import compaction_principal
from app.api.dependencies import current_user
from app.api.memory_epoch import stage_memory_clear_epoch
from app.api.memory_routes import router
from app.api.session_owner import bind_new_session_owner
from app.db.database import Base, get_db
from app.db.memory_store import MemoryStore
from app.db.models import Session


def test_working_snapshot_read_requires_owner_and_current_epoch(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "memory.db"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    owner = {"anonymous": False, "provider": "test", "api_key": "owner"}
    other = {"anonymous": False, "provider": "test", "api_key": "other"}
    user = [owner]
    with factory.begin() as db:
        session = Session(id="owned-session", title="Owned")
        db.add(session)
        bind_new_session_owner(db, session, owner, datetime.now(timezone.utc))
    MemoryStore(session_factory=factory).create_snapshot(
        session_id="owned-session", seal_id="confirmed-seal", generation=1,
        body={"goal": [{"text": "Controller bringup", "source": "test"}]},
        principal_hash=compaction_principal(owner), memory_epoch="", delete_epoch="",
    )
    app = FastAPI()
    app.include_router(router)

    def get_test_db():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = get_test_db
    app.dependency_overrides[current_user] = lambda: user[0]
    with TestClient(app) as client:
        def snapshot():
            response = client.get("/api/memory/working/owned-session")
            assert response.status_code == 200
            return response.json()["data"]["snapshot"]

        assert snapshot()["fields"]["goal"] == "Controller bringup"
        user[0] = other
        assert snapshot() is None
        user[0] = owner
        with factory.begin() as db:
            stage_memory_clear_epoch(db, datetime.now(timezone.utc))
        assert snapshot() is None
    engine.dispose()
