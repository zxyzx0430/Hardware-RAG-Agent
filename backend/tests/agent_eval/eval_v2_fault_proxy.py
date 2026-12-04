"""Test-only OpenAI-compatible upstream fault proxy.

Bind only to loopback. Forward only to an explicitly selected loopback model
endpoint. Never log prompts, authorization, upstream bodies or secret values.
A local upstream can be a real-model bridge or deterministic test service.
"""
from __future__ import annotations
import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import httpx


class Fault:
    MODES={"baseline","http_429","http_503","stream_cut"}
    def __init__(self,mode,index=1):
        if mode not in self.MODES or index<1:
            raise ValueError("invalid fault profile")
        self.mode,self.index=mode,index
        self.lock=threading.Lock()
        self.idle=threading.Condition(self.lock)
        self.active=0
        self.requests=0
        self.eligible=0
        self.selected=0
        self.injected=0
        self.completed=0

    def admit(self,path,method):
        with self.lock:
            self.requests+=1
            if method!="POST" or not urlsplit(path).path.rstrip("/").endswith("/chat/completions"):
                return False
            self.eligible+=1
            selected=self.mode!="baseline" and self.eligible==self.index
            self.selected+=int(selected)
            return selected

    def record(self,injected=False,completed=False):
        with self.lock:
            self.injected+=int(injected)
            self.completed+=int(completed)

    def receipt(self):
        with self.lock:
            return {"mode":self.mode,"target_request_index":self.index,
                    "requests":self.requests,"eligible":self.eligible,"selected":self.selected,
                    "injected":self.injected,"upstream_completed":self.completed}

    def reset(self, mode, index=1):
        """Reset only after the caller has confirmed the preceding request ended."""
        if mode not in self.MODES or index < 1:
            raise ValueError("invalid fault profile")
        with self.lock:
            if self.active:
                raise RuntimeError("cannot reset while requests are active")
            self.mode,self.index=mode,index
            self.requests=self.eligible=self.selected=self.injected=self.completed=0

    def wait_idle(self, timeout=5):
        with self.idle:
            return self.idle.wait_for(lambda: self.active == 0, timeout)


def local_url(url):
    p=urlsplit(url)
    if p.scheme!="http" or p.hostname not in {"127.0.0.1","localhost","::1"} or p.username or p.password or p.query or p.fragment or p.path not in ("","/"):
        raise ValueError("explicit loopback HTTP upstream origin required")
    return url.rstrip("/")


def make_handler(upstream,fault,receipt=None,transport=None):
    upstream=local_url(upstream)
    class Handler(BaseHTTPRequestHandler):
        protocol_version="HTTP/1.1"
        def log_message(self,*args):
            pass

        def _persist(self):
            if receipt:
                # Only aggregate counts. Use a unique receipt for each process.
                with fault.lock:
                    data={"mode":fault.mode,"target_request_index":fault.index,"requests":fault.requests,
                          "eligible":fault.eligible,"selected":fault.selected,"injected":fault.injected,"upstream_completed":fault.completed}
                    tmp=receipt.with_suffix(".tmp")
                    tmp.write_text(json.dumps(data,indent=2),encoding="utf-8")
                    tmp.replace(receipt)

        def _error(self,status):
            payload=json.dumps({"error":{"message":"synthetic evaluation fault","type":"evaluation_fault","code":status}}).encode()
            self.send_response(status)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(payload)))
            self.send_header("Connection","close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection=True

        def do_GET(self):
            self._tracked_proxy()

        def do_POST(self):
            self._tracked_proxy()

        def _tracked_proxy(self):
            with fault.idle:
                fault.active+=1
            try:
                self._proxy()
            finally:
                with fault.idle:
                    fault.active-=1
                    fault.idle.notify_all()

        def _proxy(self):
            if not self.path.startswith("/") or self.path.startswith("//") or "://" in self.path:
                self._error(400)
                return
            try:
                size=int(self.headers.get("Content-Length","0"))
                if size<0 or size>32*1024*1024:
                    self._error(413);return
                # Read the complete request before closing the connection with
                # an injected status; unread TCP data can reset the response.
                body=self.rfile.read(size) if size else None
                target=fault.admit(self.path,self.command)
                if target and fault.mode in {"http_429","http_503"}:
                    self._error(int(fault.mode.split("_")[1]))
                    fault.record(injected=True)
                    return
                headers={k:v for k,v in self.headers.items() if k.lower() in {"authorization","content-type","accept"}}
                with httpx.Client(transport=transport,trust_env=False,timeout=120) as client:
                    with client.stream(self.command,upstream+self.path,headers=headers,content=body) as response:
                        ctype=response.headers.get("content-type","application/octet-stream")
                        self.send_response(response.status_code)
                        self.send_header("Content-Type",ctype)
                        self.send_header("Connection","close")
                        self.end_headers()
                        self.close_connection=True
                        if target and fault.mode=="stream_cut" and "text/event-stream" in ctype:
                            for line in response.iter_lines():
                                self.wfile.write((line+"\n").encode())
                                self.wfile.flush()
                                if line.startswith("data:") and line.strip()!="data: [DONE]":
                                    self.wfile.write(b"\n")
                                    self.wfile.flush()
                                    fault.record(injected=True)
                                    return
                        else:
                            for chunk in response.iter_bytes():
                                self.wfile.write(chunk)
                                self.wfile.flush()
                        fault.record(completed=True)
            except (httpx.HTTPError,OSError,ValueError):
                # Once a stream has started, a closed connection is the
                # observable failure. Never write a second HTTP response.
                self.close_connection=True
            finally:
                self._persist()
    return Handler


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--upstream",required=True)
    p.add_argument("--port",type=int,required=True)
    p.add_argument("--mode",choices=sorted(Fault.MODES),required=True)
    p.add_argument("--index",type=int,default=1)
    p.add_argument("--receipt",type=Path,required=True)
    a=p.parse_args()
    if a.receipt.exists():p.error("select a fresh receipt")
    a.receipt.parent.mkdir(parents=True,exist_ok=True)
    fault=Fault(a.mode,a.index)
    a.receipt.write_text(json.dumps(fault.receipt(),indent=2),encoding="utf-8")
    server=ThreadingHTTPServer(("127.0.0.1",a.port),make_handler(a.upstream,fault,a.receipt))
    try:
        print("fault proxy listening",a.port,flush=True)
        server.serve_forever()
    finally:
        server.server_close()


if __name__=="__main__":
    main()
