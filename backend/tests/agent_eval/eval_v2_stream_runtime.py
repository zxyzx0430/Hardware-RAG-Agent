"""Test-only ASGI observation of actual client disconnects.

No model or tool output is fabricated. Gate the selected SSE boundary after
sending it, so the client can close before the response is fully transmitted.
A missing ASGI disconnect receipt is unavailable evidence, not a pass.
"""
from __future__ import annotations
import asyncio
import hashlib
import json
import time

BOUNDARIES=("first_event","first_text","done")
# Each treatment has its own successful normal reference.  The pre-event
# boundary is now observed directly, so a separate first non-text event is not
# required when a provider begins with text.
ALL_BOUNDARIES=("before_event","first_text","done")


def matches(event,boundary):
    if boundary=="first_event":
        return type(event.get("seq")) is int and event["seq"]>=1 and event.get("type")!="done"
    if boundary=="first_text":
        return event.get("type")=="text" and isinstance(event.get("content"),str) and bool(event["content"].strip())
    if boundary=="done":
        return event.get("type")=="done"
    return False


class DisconnectObserver:
    def __init__(self,app,control,*,gate_seconds=8):
        self.app=app
        self.control=control
        self.gate_seconds=gate_seconds

    async def __call__(self,scope,receive,send):
        if scope.get("type")!="http" or scope.get("method")!="POST" or scope.get("path")!="/api/chat":
            return await self.app(scope,receive,send)
        row=self.control.active("ST10_DISCONNECT")
        headers=dict(scope.get("headers",[]))
        if (row is None or row.get("phase")!="treatment" or row.get("boundary") not in {"before_event",*BOUNDARIES}
                or headers.get(b"x-pinproof-eval-nonce")!=row["nonce"].encode()):
            return await self.app(scope,receive,send)
        row=self.control.claim("ST10_DISCONNECT")
        if row is None:
            return await self.app(scope,receive,send)
        run_id=None
        buffer=b""
        selected=None
        disconnect=False
        recorded=False
        sent_at=None
        # Receipt does not contain prompts, model output, or authorization.
        def record(kind):
            nonlocal recorded
            if recorded:return
            recorded=True
            self.control.receipt(row,target="asgi_disconnect",boundary=row["boundary"],
                                 run_id=run_id,observed=kind=="http.disconnect",
                                 event_seq=selected.get("seq") if selected else None,
                                 event_type=selected.get("type") if selected else None,
                                 frame_sha256=selected.get("frame_sha256") if selected else None,
                                 selected=selected is not None,kind=kind,
                                 selected_monotonic_ns=sent_at,
                                 observed_monotonic_ns=time.monotonic_ns())

        async def observed_receive():
            nonlocal disconnect
            message=await receive()
            if message.get("type")=="http.disconnect":
                disconnect=True
                record("http.disconnect")
            return message

        async def observed_send(message):
            nonlocal run_id,buffer,selected,sent_at
            if message["type"]=="http.response.start":
                raw=dict(message.get("headers",[])).get(b"x-run-id")
                run_id=raw.decode("utf-8") if raw else None
                if row["boundary"]=="before_event":
                    selected={"seq":0,"type":"response_start","frame_sha256":None}
                    await send(message)
                    sent_at=time.monotonic_ns()
                    await asyncio.sleep(self.gate_seconds)
                    if not disconnect:record("gate_timeout")
                    return
            if message["type"]=="http.response.body" and selected is None:
                body=message.get("body",b"")
                old_len=len(buffer)
                buffer+=body
                if len(buffer)>4*1024*1024:
                    raise ValueError("oversized SSE evaluation buffer")
                consumed=0
                while b"\n\n" in buffer:
                    frame,buffer=buffer.split(b"\n\n",1)
                    consumed+=len(frame)+2
                    lines=[line[5:].lstrip() for line in frame.splitlines() if line.startswith(b"data:")]
                    if not lines:continue
                    try:event=json.loads(b"\n".join(lines))
                    except (ValueError,UnicodeError):continue
                    if isinstance(event,dict) and matches(event,row["boundary"]):
                        selected={"seq":event.get("seq"),"type":event.get("type"),
                                  "frame_sha256":hashlib.sha256(frame).hexdigest()}
                        break
                if selected is not None:
                    # A producer may put multiple SSE frames into one ASGI
                    # message. Do not transmit the bytes after the selected
                    # boundary before observing the client's close.
                    cut=consumed-old_len
                    if not 0<cut<=len(body):
                        raise ValueError("invalid SSE frame boundary")
                    remainder=body[cut:]
                    await send({**message,"body":body[:cut],"more_body":True})
                    sent_at=time.monotonic_ns()
                    await asyncio.sleep(self.gate_seconds)
                    if not disconnect:record("gate_timeout")
                    if remainder or not message.get("more_body",False):
                        await send({**message,"body":remainder})
                    return
            await send(message)
        try:
            await self.app(scope,observed_receive,observed_send)
        finally:
            if not recorded:
                record("response_closed_without_disconnect")
