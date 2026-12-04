"""Manage a persistent synthetic-only KB fixture. Not an OS sandbox or Agent runtime."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from . import golden, eval_v2_runtime_launcher


class Embeddings(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_POST(self):
        try:
            if self.path!="/v1/embeddings": raise ValueError()
            size=int(self.headers.get("Content-Length", "0"))
            if not 0<size<1_000_000: raise ValueError()
            data=json.loads(self.rfile.read(size)); values=data["input"]
            if isinstance(values,str): values=[values]
            if not isinstance(values,list) or not values or not all(isinstance(x,str) for x in values): raise ValueError()
            rows=[{"object":"embedding","index":i,"embedding":[(b+1)/256 for b in hashlib.sha256(x.encode()).digest()[:16]]} for i,x in enumerate(values)]
            body=json.dumps({"object":"list","data":rows,"model":"synthetic-preflight","usage":{"prompt_tokens":1,"total_tokens":1}}).encode()
            self.send_response(200);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(body)));self.end_headers();self.wfile.write(body)
        except (ValueError,TypeError,KeyError): self.send_error(400)


class FixtureOnly:
    """Deny Agent, settings, filesystem, serial, build and arbitrary KB configuration."""
    def __init__(self, app, embedding_url): self.app=app;self.embedding_url=embedding_url
    async def __call__(self, scope, receive, send):
        if scope["type"]!="http":
            if scope["type"]=="lifespan": await self.app(scope,receive,send)
            else: await send({"type":"websocket.close","code":1008})
            return
        method=scope["method"];path=scope["path"]
        exact={("GET","/health"),("GET","/api/pinproof-eval-fault-runtime"),
               ("GET","/api/devices"),("POST","/api/auth/local-session"),
               ("GET","/api/kb/collections"),("POST","/api/kb/collections"),
               ("POST","/api/kb/upload"),("GET","/api/kb/list"),("POST","/api/kb/delete")}
        document=method=="GET" and path.startswith("/api/kb/documents/") and path.endswith("/chunks")
        if (method,path) not in exact and not document:
            await send({"type":"http.response.start","status":403,"headers":[]});await send({"type":"http.response.body","body":b"fixture-only"});return
        if (method,path)==("POST","/api/kb/collections"):
            body=b""
            while True:
                event=await receive()
                if event["type"]!="http.request": return
                body+=event.get("body",b"")
                if len(body)>65536: break
                if not event.get("more_body",False): break
            try:
                data=json.loads(body)
                allowed=(len(body)<=65536 and isinstance(data,dict) and data.get("embedding_base_url")==self.embedding_url
                         and data.get("embedding_model")=="synthetic-preflight" and data.get("embedding_api_key")=="synthetic-preflight-only")
            except (ValueError,TypeError): allowed=False
            if not allowed:
                await send({"type":"http.response.start","status":403,"headers":[]});await send({"type":"http.response.body","body":b"synthetic embedding required"});return
            sent=False
            async def replay():
                nonlocal sent
                if not sent:
                    sent=True;return {"type":"http.request","body":body,"more_body":False}
                return await receive()
            await self.app(scope,replay,send);return
        await self.app(scope,receive,send)


def serve(instance):
    instance=Path(instance).resolve(); backend=Path(__file__).resolve().parents[2]
    if backend.parent!=instance or any((p/".git").exists() for p in (backend,*backend.parents)):
        raise ValueError("disposable backend copy required")
    for key in ("SQLITE_DB_PATH","HWRAG_APP_DATA_DIR","HARDWARE_AGENT_HOME","TEMP","TMP"):
        val=os.environ.get(key)
        if not val or not Path(val).resolve().is_relative_to(instance) or Path(val).resolve().is_relative_to(backend): raise ValueError("invalid disposable path")
    if Path(os.environ["SQLITE_DB_PATH"]).exists() or os.environ.get("LLM_BASE_URL")!="http://127.0.0.1:1" or any(os.environ.get(k) for k in ("LLM_API_KEY","EMBEDDING_API_KEY","TAVILY_API_KEY","OPENAI_API_KEY")):
        raise ValueError("fresh database and no credentials required")
    from .eval_v2_fault_runtime import Controller,install,IDS
    control=Controller(instance/"private-control");control.ready_id=uuid.uuid4().hex;install(control)
    from app import main as product
    from app.api import auth
    product._warmup_rag_models_background=lambda:None
    if not auth.STORE_PATH.resolve().is_relative_to(backend) or auth.STORE_PATH.exists(): raise ValueError("unsafe auth store")
    auth.store_provider_key("openai","synthetic-preflight-only","http://127.0.0.1:1/v1")
    identity={"runtime_id":control.ready_id,"profiles":sorted(IDS),"simulated_runner_entrypoints":True}
    @product.app.get("/api/pinproof-eval-fault-runtime")
    def runtime_identity(): return identity
    (control.root/"ready.json").write_text(json.dumps(identity),encoding="utf-8")
    embedding=ThreadingHTTPServer(("127.0.0.1",0),Embeddings)
    threading.Thread(target=embedding.serve_forever,daemon=True).start()
    embedding_url=f"http://127.0.0.1:{embedding.server_port}/v1"
    sock=socket.socket();sock.bind(("127.0.0.1",0));sock.listen();port=sock.getsockname()[1]
    import uvicorn
    from .eval_v2_stream_runtime import DisconnectObserver
    server=uvicorn.Server(uvicorn.Config(FixtureOnly(DisconnectObserver(product.app,control),embedding_url),log_level="error",access_log=False))
    worker=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True);worker.start()
    deadline=time.monotonic()+90
    while not server.started and worker.is_alive() and time.monotonic()<deadline:time.sleep(.1)
    if not server.started: raise RuntimeError("startup failed")
    token=uuid.uuid4().hex
    receipt={"url":f"http://127.0.0.1:{port}","runtime_id":control.ready_id,"control":str(control.root),
             "embedding_url":embedding_url,"embedding_model":"synthetic-preflight", "stop_token":token,
             "agent_enabled":False,"physical_devices":False,"os_isolation_attested":False}
    (instance/"persistent-ready.json").write_text(json.dumps(receipt),encoding="utf-8")
    try:
        while worker.is_alive():
            try: stop=(instance/"stop.json").read_text(encoding="utf-8")
            except OSError: stop=""
            if stop==token: break
            time.sleep(.2)
    finally:
        server.should_exit=True;worker.join(timeout=15);sock.close();embedding.shutdown();embedding.server_close()
        (instance/"persistent-stopped.json").write_text(json.dumps({"runtime_id":control.ready_id,"stopped":not worker.is_alive()}),encoding="utf-8")
    return 0 if not worker.is_alive() else 2


def status(instance):
    root=Path(instance).resolve(); ready=json.loads((root/"persistent-ready.json").read_text(encoding="utf-8"))
    from .eval_v2_admission import origin
    port=origin(ready["url"]); embedding_port=origin(ready["embedding_url"].removesuffix("/v1"))
    if not ready["embedding_url"].endswith("/v1"): raise ValueError("invalid embedding URL")
    if (port==embedding_port or not isinstance(ready.get("runtime_id"),str)
            or len(ready["runtime_id"])!=32 or not Path(ready["control"]).resolve().is_relative_to(root)
            or ready.get("agent_enabled") is not False or ready.get("physical_devices") is not False
            or ready.get("os_isolation_attested") is not False):
        raise ValueError("unsafe fixture receipt")
    with httpx.Client(trust_env=False,timeout=5) as client:
        identity=client.get(ready["url"]+"/api/pinproof-eval-fault-runtime").json()
        if identity.get("runtime_id")!=ready["runtime_id"] or client.get(ready["url"]+"/health").json()!={"status":"healthy"}: raise ValueError("runtime identity mismatch")
    return {k:v for k,v in ready.items() if k!="stop_token"}


def start(scratch,timeout=180):
    scratch=Path(scratch).resolve()
    if scratch.is_relative_to(golden.ROOT): raise ValueError("scratch must be outside checkout")
    scratch.mkdir(parents=True,exist_ok=True)
    root=Path(tempfile.mkdtemp(prefix="pinproof-kb-runtime-",dir=scratch))
    env=eval_v2_runtime_launcher.clean_env(root);backend=golden._copy_isolated_backend(root)
    with (root/"runtime.log").open("wb") as log:
        proc=subprocess.Popen([sys.executable,"-B","-m","tests.agent_eval.eval_v2_persistent_runtime","serve","--instance",str(root)],cwd=backend,env=env,stdout=log,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline and proc.poll() is None:
        if (root/"persistent-ready.json").is_file():
            try: return {"instance":str(root),**status(root)}
            except (OSError,ValueError,httpx.HTTPError): pass
        time.sleep(.2)
    if proc.poll() is None:proc.terminate();proc.wait(timeout=15)
    raise RuntimeError("fixture startup failed; inspect "+str(root/"runtime.log"))


def stop(instance,timeout=30):
    root=Path(instance).resolve();live=status(root)
    ready=json.loads((root/"persistent-ready.json").read_text(encoding="utf-8"))
    (root/"stop.json").write_text(ready["stop_token"],encoding="utf-8")
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        try:
            receipt=json.loads((root/"persistent-stopped.json").read_text(encoding="utf-8"))
            if receipt=={"runtime_id":live["runtime_id"],"stopped":True}:return receipt
        except (OSError,ValueError): pass
        time.sleep(.2)
    raise RuntimeError("stop not confirmed")


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("action",choices=("start","status","stop","serve"));p.add_argument("--scratch");p.add_argument("--instance");a=p.parse_args()
    result=start(a.scratch) if a.action=="start" else status(a.instance) if a.action=="status" else stop(a.instance) if a.action=="stop" else serve(a.instance)
    print(json.dumps(result),flush=True)
    return 0

if __name__=="__main__":raise SystemExit(main())
