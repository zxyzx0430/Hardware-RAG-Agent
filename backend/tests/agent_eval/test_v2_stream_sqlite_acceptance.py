"""Loopback ASGI + product SQLite run writer/replay; no Agent or model call."""
import asyncio
import json
import socket
import threading
import time
import uuid

import httpx
import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from app.db import recovery_models  # noqa: F401 -- register real product tables
from app.db.database import Base
from app.db.run_store import RunStore, RuntimeRunStore
from src.agent.run_events import RunBus, RunEventWriter, iterate_run_events

from .eval_v2_fault_runtime import Controller, IDS
from .eval_v2_server_fault_probes import Bridge
from .eval_v2_stream_live import branch
from .eval_v2_stream_runtime import ALL_BOUNDARIES, DisconnectObserver

MARKER="FIX-0123456789ABCDEF0123"


def test_detached_run_survives_disconnect_and_sqlite_reopen(tmp_path):
    database=tmp_path/"runs.sqlite"
    engine=create_engine(f"sqlite:///{database}",connect_args={"check_same_thread":False,"timeout":15})
    Base.metadata.create_all(bind=engine)
    factory=sessionmaker(autocommit=False,autoflush=False,expire_on_commit=False,bind=engine)
    store=RuntimeRunStore(RunStore(session_factory=factory));bus=RunBus()
    control_root=tmp_path/"control";control_root.mkdir()
    workspace=tmp_path/"workspace";workspace.mkdir()
    control=Controller(control_root);control.ready_id="sqlite-runtime"
    ready={"runtime_id":control.ready_id,"profiles":sorted(IDS),"simulated_runner_entrypoints":True}
    (control_root/"ready.json").write_text(json.dumps(ready),encoding="utf-8")
    completion_times={};tasks=set()

    async def chat(request:Request):
        body=await request.json();rid="r_"+uuid.uuid4().hex
        store.create_run({"id":rid,"session_id":body["session_id"],"status":"running"})
        writer=RunEventWriter(store,rid,bus=bus)
        async def produce():
            await asyncio.sleep(.25)
            assert writer.append("run_started",{}) is not None
            assert writer.append("text",{"content":MARKER}) is not None
            assert writer.append("done",{"success":True,"completed":True}) is not None
            store.update_run_status(rid,"completed")
            completion_times[rid]=time.monotonic_ns()
            bus.close(rid)
        task=asyncio.create_task(produce());tasks.add(task);task.add_done_callback(tasks.discard)
        return StreamingResponse(iterate_run_events(rid,store=store,bus=bus,heartbeat_interval=.1),
                                 media_type="text/event-stream",headers={"X-Run-Id":rid})

    async def replay(request:Request):
        rid=request.path_params["rid"]
        after=int(request.headers["last-event-id"].rsplit(":",1)[1])
        return StreamingResponse(iterate_run_events(rid,after,store=store,bus=bus,heartbeat_interval=.1),
                                 media_type="text/event-stream")

    async def status(request:Request):
        rid=request.path_params["rid"]
        return JSONResponse({"success":True,"run":{**store.get_run(rid),
            "pending_approvals":store.list_pending_approvals(rid,status="pending")}})

    async def identity(request):return JSONResponse(ready)
    app=Starlette(routes=[Route("/api/chat",chat,methods=["POST"]),Route("/api/runs/{rid}/events",replay),
                          Route("/api/runs/{rid}",status),Route("/api/pinproof-eval-fault-runtime",identity)])
    sock=socket.socket();sock.bind(("127.0.0.1",0));sock.listen();port=sock.getsockname()[1]
    server=uvicorn.Server(uvicorn.Config(DisconnectObserver(app,control,gate_seconds=3),lifespan="off",log_level="error"))
    thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True);thread.start()
    deadline=time.monotonic()+8
    while not server.started and time.monotonic()<deadline:time.sleep(.025)
    assert server.started
    results=[]
    try:
        with httpx.Client(trust_env=False,timeout=12) as client:
            class Harness:
                root=workspace;url=f"http://127.0.0.1:{port}/api";headers={};model="fixture";provider=None
                def __init__(self):self.client=client;self.runs=[]
                def session(self,name):
                    root=workspace/name;root.mkdir();return name,root
            h=Harness();bridge=Bridge(control_root,h)
            try:
                for boundary in ALL_BOUNDARIES:results.append(branch(h,bridge,boundary,MARKER))
            finally:bridge.close()
        pre=next(row for row in results if row["boundary"]=="before_event")
        assert completion_times[pre["treatment_run_id"]]>pre["server_receipt"]["observed_monotonic_ns"]
    finally:
        server.should_exit=True;thread.join(timeout=8);sock.close();engine.dispose()
    assert not thread.is_alive()

    # Open a new engine: the evidence survives connection/engine disposal.
    reopened_engine=create_engine(f"sqlite:///{database}")
    reopened=RuntimeRunStore(RunStore(session_factory=sessionmaker(bind=reopened_engine,expire_on_commit=False)))
    try:
        for row in results:
            rid=row["treatment_run_id"]
            assert reopened.get_run(rid)["status"]=="completed"
            stored=reopened.list_run_events(rid)
            assert [event["seq"] for event in stored]==[1,2,3]
            assert stored[1]["payload"]["content"]==MARKER
            assert stored[2]["type"]=="done"
    finally:reopened_engine.dispose()
