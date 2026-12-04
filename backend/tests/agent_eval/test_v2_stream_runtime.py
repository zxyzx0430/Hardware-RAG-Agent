"""Real loopback ASGI transport tests; scripted SSE, no Agent/model execution."""
import asyncio
import hashlib
import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from starlette.responses import StreamingResponse
from .eval_v2_fault_runtime import Controller
from .eval_v2_stream_runtime import DisconnectObserver,BOUNDARIES
from .eval_v2_stream_live import frames,events
from .eval_v2_state_probes import ProbeFailure


def make_frames():
    return [{"type":"run_started","run_id":"fixture","seq":1},
            {"type":"text","run_id":"fixture","seq":2,"content":"FIX-0123456789ABCDEF0123"},
            {"type":"done","run_id":"fixture","seq":3,"success":True,"completed":True}]


def wire(row):
    return f"id: fixture:{row['seq']}\ndata: {json.dumps(row)}"


@pytest.mark.parametrize("boundary",BOUNDARIES)
def test_real_server_observes_exact_client_disconnect(tmp_path,boundary):
    c=Controller(tmp_path);c.ready_id="scripted-transport"
    nonce="a"*32
    (tmp_path/"active.json").write_text(json.dumps({"profile":"ST10_DISCONNECT","phase":"treatment",
        "nonce":nonce,"marker":"FIX-0123456789ABCDEF0123","boundary":boundary}),encoding="utf-8")

    async def app(scope,receive,send):
        async def generate():
            for row in make_frames():
                yield (wire(row)+"\n\n").encode()
                await asyncio.sleep(.02)
        await StreamingResponse(generate(),media_type="text/event-stream",
                                headers={"X-Run-Id":"fixture"})(scope,receive,send)
    sock=socket.socket()
    sock.bind(("127.0.0.1",0));sock.listen()
    port=sock.getsockname()[1]
    server=uvicorn.Server(uvicorn.Config(DisconnectObserver(app,c,gate_seconds=3),
                           host="127.0.0.1",port=port,lifespan="off",log_level="error",access_log=False))
    thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
    thread.start()
    try:
        deadline=time.monotonic()+8
        while not server.started and time.monotonic()<deadline:time.sleep(.025)
        assert server.started
        with httpx.Client(trust_env=False,timeout=5) as client:
            with client.stream("POST",f"http://127.0.0.1:{port}/api/chat",
                               headers={"X-PinProof-Eval-Nonce":nonce},json={}) as response:
                prefix=frames(response,"fixture",boundary=boundary)
        path=tmp_path/"receipts.jsonl"
        deadline=time.monotonic()+5
        while not path.exists() and time.monotonic()<deadline:time.sleep(.025)
        receipt=json.loads(path.read_text(encoding="utf-8").strip())
        assert receipt["observed"] is True and receipt["kind"]=="http.disconnect",receipt
        assert receipt["event_seq"]==prefix[-1]["event"]["seq"]
        assert receipt["frame_sha256"]==prefix[-1]["frame_sha256"]
        assert receipt["runtime_id"]==c.ready_id and receipt["nonce"]==nonce
    finally:
        server.should_exit=True;thread.join(timeout=8);sock.close()
    assert not thread.is_alive()


def test_frames_reject_forged_run_identity_and_gap():
    for row in ({"type":"done","run_id":"other","seq":1},{"type":"done","run_id":"fixture","seq":2}):
        resp=httpx.Response(200,text=wire(row)+"\n\n",headers={"content-type":"text/event-stream"},
                            request=httpx.Request("GET","http://fixture"))
        with pytest.raises(ProbeFailure):frames(resp,"fixture")


def test_only_treatment_with_matching_nonce_is_gated(tmp_path):
    c=Controller(tmp_path)
    (tmp_path/"active.json").write_text(json.dumps({"profile":"ST10_DISCONNECT","phase":"treatment",
        "nonce":"a"*32,"marker":"FIX-0123456789ABCDEF0123","boundary":"first_event"}),encoding="utf-8")
    emitted=[]
    async def app(scope,receive,send):
        await send({"type":"http.response.start","status":200,"headers":[]})
        await send({"type":"http.response.body","body":b"ok","more_body":False})
    async def send(message):emitted.append(message)
    async def receive():return {"type":"http.disconnect"}
    asyncio.run(DisconnectObserver(app,c)({"type":"http","method":"POST","path":"/api/chat",
                "headers":[(b"x-pinproof-eval-nonce",b"wrong")]},receive,send))
    assert len(emitted)==2 and not (tmp_path/"receipts.jsonl").exists()
