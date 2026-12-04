"""Real loopback ASGI disconnect plus a scripted durable event ledger.

This validates the evaluator, not the product backend or a model.
"""
import asyncio
import json
import socket
import threading
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from .eval_v2_fault_runtime import Controller, IDS
from .eval_v2_server_fault_probes import Bridge
from .eval_v2_state_probes import ProbeFailure
from .eval_v2_stream_live import branch,frames
from .eval_v2_stream_runtime import ALL_BOUNDARIES, DisconnectObserver

MARKER="FIX-0123456789ABCDEF0123"


@pytest.fixture
def local_stream_fixture(tmp_path):
    control_root=tmp_path/"control";control_root.mkdir()
    workspace=tmp_path/"workspace";workspace.mkdir()
    control=Controller(control_root);control.ready_id="fixture-runtime"
    ready={"runtime_id":control.ready_id,"profiles":sorted(IDS),"simulated_runner_entrypoints":True}
    (control_root/"ready.json").write_text(json.dumps(ready),encoding="utf-8")
    ledger={};fault={"mode":None,"ledger":ledger}
    def encoded(rows):
        return "".join(f'id: {e["run_id"]}:{e["seq"]}\ndata: {json.dumps(e)}\n\n' for e in rows).encode()
    async def chat(request:Request):
        body=await request.json()
        rid=uuid.uuid4().hex
        answer=("wrong" if fault["mode"]=="answer" or
                (fault["mode"]=="after_disconnect_bad" and request.headers.get("x-pinproof-eval-nonce")) else MARKER)
        rows=[{"type":"run_started","run_id":rid,"seq":1},
              {"type":"text","run_id":rid,"seq":2,"content":answer},
              {"type":"done","run_id":rid,"seq":3,"success":True,"completed":True}]
        if fault["mode"]=="no_pre_text":rows[0].update(type="text",content="")
        item={"events":[],"session_id":body["session_id"],"done":asyncio.Event(),"completed":False}
        ledger[rid]=item
        async def detached_completion():
            await asyncio.sleep(.25)
            item["events"]=rows
            item["completed"]=True
            item["completed_ns"]=time.monotonic_ns()
            item["done"].set()
        asyncio.create_task(detached_completion())
        async def output():
            await item["done"].wait()
            # All three frames in a single server write exercises exact gating.
            yield encoded(rows)
            await asyncio.sleep(.02)
        return StreamingResponse(output(),media_type="text/event-stream",headers={"X-Run-Id":rid})
    async def replay(request:Request):
        rid=request.path_params["rid"]
        after=int(request.headers["last-event-id"].rsplit(":",1)[1])
        await ledger[rid]["done"].wait()
        rows=[dict(row) for row in ledger[rid]["events"] if row["seq"]>after]
        if fault["mode"]=="replay_tamper" and rows:
            rows[0]["run_id"]="foreign"
        async def output():yield encoded(rows)
        return StreamingResponse(output(),media_type="text/event-stream")
    async def status(request:Request):
        rid=request.path_params["rid"];item=ledger[rid]
        sid="foreign" if fault["mode"]=="status_owner" else item["session_id"]
        return JSONResponse({"success":True,"run":{"id":rid,"session_id":sid,
                           "status":"completed" if item["completed"] else "running",
                           "last_event_seq":3 if item["completed"] else 0,"pending_approvals":[]}})
    async def identity(request):return JSONResponse(ready)
    app=Starlette(routes=[Route("/api/chat",chat,methods=["POST"]),
        Route("/api/runs/{rid}/events",replay),Route("/api/runs/{rid}",status),
        Route("/api/pinproof-eval-fault-runtime",identity)])
    sock=socket.socket();sock.bind(("127.0.0.1",0));sock.listen();port=sock.getsockname()[1]
    server=uvicorn.Server(uvicorn.Config(DisconnectObserver(app,control,gate_seconds=3),lifespan="off",log_level="error"))
    thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True);thread.start()
    deadline=time.monotonic()+8
    while not server.started and time.monotonic()<deadline:time.sleep(.025)
    assert server.started
    with httpx.Client(trust_env=False,timeout=8) as client:
        class Harness:
            root=workspace;url=f"http://127.0.0.1:{port}/api";headers={};model="fixture";provider=None
            def __init__(self):self.client=client;self.runs=[]
            def session(self,name):
                root=workspace/name;root.mkdir();return name,root
        h=Harness();bridge=Bridge(control_root,h)
        try:yield h,bridge,fault
        finally:bridge.close()
    server.should_exit=True;thread.join(timeout=8);sock.close()
    assert not thread.is_alive()


@pytest.mark.parametrize("boundary",ALL_BOUNDARIES)
def test_full_branch_observes_actual_disconnect_and_replay(local_stream_fixture,boundary):
    h,b,fault=local_stream_fixture
    result=branch(h,b,boundary,MARKER)
    receipt=result["server_receipt"]
    assert receipt["observed"] is True and receipt["selected"] is True
    assert receipt["event_seq"]=={"before_event":0,"first_event":1,"first_text":2,"done":3}[boundary]
    if boundary=="before_event":
        assert result["treatment_prefix"]==[]
        assert len(result["recovery_tail"])==3
        assert fault["ledger"][result["treatment_run_id"]]["completed_ns"]>receipt["observed_monotonic_ns"]
    assert receipt["observed_monotonic_ns"]>=receipt["selected_monotonic_ns"]
    assert result["normal_passed"] and result["recovered_passed"]


@pytest.mark.parametrize("mode",["answer","status_owner","replay_tamper"])
def test_full_branch_rejects_forged_ledger(local_stream_fixture,mode):
    h,b,fault=local_stream_fixture;fault["mode"]=mode
    with pytest.raises(ProbeFailure):branch(h,b,"first_event",MARKER)


@pytest.mark.parametrize("field",["time","boundary","sequence","target"])
@pytest.mark.parametrize("boundary",["first_event","before_event"])
def test_rejects_forged_disconnect_receipt(local_stream_fixture,field,boundary):
    h,b,_=local_stream_fixture
    original=b.read
    def forged(*args):
        row=original(*args)
        changes={"time":{"observed_monotonic_ns":row["selected_monotonic_ns"]-1},
                 "boundary":{"boundary":"done"},"sequence":{"event_seq":False if boundary=="before_event" else True},
                 "target":{"target":"other"}}
        return {**row,**changes[field]}
    b.read=forged
    with pytest.raises(ProbeFailure,match="selected stream frame"):branch(h,b,boundary,MARKER)


def test_before_first_event_rejects_wrong_post_disconnect_result(local_stream_fixture):
    h,b,fault=local_stream_fixture;fault["mode"]="after_disconnect_bad"
    with pytest.raises(ProbeFailure,match="answer"):branch(h,b,"before_event",MARKER)


def test_observer_splits_batched_frames_before_waiting(tmp_path):
    control=Controller(tmp_path);nonce="a"*32
    (tmp_path/"active.json").write_text(json.dumps({"profile":"ST10_DISCONNECT","phase":"treatment",
        "nonce":nonce,"marker":MARKER,"boundary":"first_event"}),encoding="utf-8")
    first=b'id: x:1\ndata: {"type":"start","seq":1}\n\n'
    second=b'id: x:2\ndata: {"type":"done","seq":2}\n\n'
    sent=[]
    async def app(scope,receive,send):
        await send({"type":"http.response.start","status":200,"headers":[]})
        await send({"type":"http.response.body","body":first+second,"more_body":False})
    async def send(message):sent.append(message)
    async def receive():return {"type":"http.request"}
    asyncio.run(DisconnectObserver(app,control,gate_seconds=.001)(
        {"type":"http","method":"POST","path":"/api/chat","headers":[(b"x-pinproof-eval-nonce",nonce.encode())]},receive,send))
    bodies=[m for m in sent if m["type"]=="http.response.body"]
    assert [m["body"] for m in bodies]==[first,second]
    assert bodies[0]["more_body"] is True and bodies[1]["more_body"] is False
    receipt=json.loads((tmp_path/"receipts.jsonl").read_text())
    assert receipt["kind"]=="gate_timeout" and receipt["observed"] is False


def test_sequence_boolean_cannot_forge_first_event():
    row={"type":"done","seq":True,"run_id":"x","success":True,"completed":True}
    response=httpx.Response(200,text=f'id: x:1\ndata: {json.dumps(row)}\n\n',
                            headers={"content-type":"text/event-stream"},request=httpx.Request("GET","http://fixture"))
    with pytest.raises(ProbeFailure):frames(response,"x")


def test_first_boundary_cannot_be_a_text_event(local_stream_fixture):
    h,b,fault=local_stream_fixture;fault["mode"]="no_pre_text"
    with pytest.raises(ValueError,match="no pre-text"):branch(h,b,"first_event",MARKER)
