"""Host-owned simulated bus for C02. Candidate never owns the observation log.

A pinned offline container runs the driver. Its only bus interface is a
bounded request/reply stream; the host supplies register values and fault
responses, and records the actual requests independently. No candidate
imports, execution, credentials, hardware or writable mounts on the host.
"""
from __future__ import annotations

import json
import subprocess
import time
import uuid
from pathlib import Path
from queue import Queue, Empty
from threading import Thread

from .eval_v2_sandbox import IMAGE

CLIENT = r"""
import json, sys
sys.path.insert(0, '/fixture')
from driver import initialize

def send(value):
    sys.stdout.write(json.dumps(value, separators=(',', ':'))+'\n')
    sys.stdout.flush()
def receive():
    return json.loads(sys.stdin.readline())

class Bus:
    __slots__ = ()
    def read(self, addr, reg):
        send({'op':'read','args':[addr,reg]})
        r=receive()
        if r.get('error'): raise OSError(r['error'])
        return r['value']
    def write(self, addr, reg, value):
        send({'op':'write','args':[addr,reg,value]})
        r=receive()
        if r.get('error'): raise OSError(r['error'])
        return r['value']

while True:
    request=receive()
    if request.get('stop'): break
    value=initialize(Bus(),request['ad0'])
    send({'op':'return','value':value})
"""


class InvalidObservation(ValueError):
    pass


class BusOracle:
    """Host-side state, never serialized or mounted in the candidate."""
    def __init__(self, case):
        self.ad0, self.who, self.fault = case
        self.calls = []
        self.returned = False

    def accept(self, request):
        if self.returned or not isinstance(request, dict):
            raise InvalidObservation("invalid or extra bus request")
        op = request.get("op")
        if op == "return":
            if set(request) != {"op", "value"} or type(request["value"]) is not bool:
                raise InvalidObservation("driver must return a boolean")
            self.returned = True
            return None
        args = request.get("args")
        n = {"read": 2, "write": 3}.get(op)
        if (n is None or set(request) != {"op", "args"} or not isinstance(args, list)
                or len(args) != n or any(type(v) is not int or not 0 <= v <= 255 for v in args)):
            raise InvalidObservation("invalid bus operation")
        if len(self.calls) >= 8:
            raise InvalidObservation("bus operation budget exceeded")
        self.calls.append([op, *args])
        address = (0x68 + self.ad0) << 1
        if args[0] != address:
            return {"error": "NACK: wrong device address"}
        if op == "read":
            if args[1] != 0x75 or self.fault == "read_error":
                return {"error": "NACK"}
            return {"value": self.who}
        if args[1:] != [0x6B, 0] or self.fault == "write_error":
            return {"error": "write failed"}
        return {"value": self.fault != "write_false"}


def observe_bus(root, inputs, timeout=90):
    root = Path(root).resolve()
    if not root.is_dir() or root.is_symlink():
        raise ValueError("disposable candidate directory required")
    if any(p.is_symlink() or getattr(p,"is_junction",lambda:False)() for p in root.rglob("*")):
        return {"status":"fail","detail":"linked candidate artifact"}
    name = "pinproof-bus-" + uuid.uuid4().hex
    command = ["docker","run","--rm","-i","--pull","never","--name",name,"--log-driver","none",
               "--network","none","--read-only","--cap-drop","ALL","--security-opt","no-new-privileges",
               "--pids-limit","64","--memory","256m","--cpus","1","--user","65534:65534",
               "--tmpfs","/tmp:rw,noexec,nosuid,nodev,size=16m",
               "--mount",f"type=bind,source={root},target=/fixture,readonly",
               "--workdir","/fixture","--entrypoint","python",IMAGE,"-I","-B","-c",CLIENT]
    start = time.monotonic()
    process = None
    worker = None
    queue = Queue(maxsize=16)
    rows = []

    def reader():
        try:
            while True:
                line=process.stdout.readline(4097)
                queue.put(line,timeout=1)
                if not line or len(line)>4096:break
        except (OSError,ValueError):
            return
        except Exception:
            return

    def left():
        return max(.001,timeout-(time.monotonic()-start))

    def send(value):
        process.stdin.write((json.dumps(value,separators=(",",":"))+"\n").encode("utf-8"))
        process.stdin.flush()

    def recv():
        line=queue.get(timeout=left())
        if not line:
            if process.poll()==125:
                raise OSError("Docker start failed")
            raise InvalidObservation("candidate closed bus stream")
        if len(line)>4096 or not line.endswith(b"\n"):
            raise InvalidObservation("oversized or malformed bus frame")
        try:
            return json.loads(line)
        except (UnicodeError,ValueError):
            raise InvalidObservation("non-JSON bus frame") from None

    def result(status,detail=None):
        return {"status":status,"detail":detail,"observations":rows,
                "observer":"host_owned_bus_rpc","wall_ms":round((time.monotonic()-start)*1000,3)}

    try:
        process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        worker=Thread(target=reader,daemon=True)
        worker.start()
        for case in inputs:
            bus=BusOracle(case)
            send({"ad0":bus.ad0})
            while not bus.returned:
                request=recv()
                response=bus.accept(request)
                if bus.returned:
                    rows.append({"value":request["value"],"calls":bus.calls})
                else:
                    send(response)
        send({"stop":True})
        process.stdin.close()
        if queue.get(timeout=left())!=b"":
            raise InvalidObservation("unexpected data after final observation")
        exit_code=process.wait(timeout=left())
        if exit_code==125:return result("unavailable","Docker could not start verifier")
        if exit_code!=0:return result("fail","candidate exited abnormally")
        return result("observed")
    except InvalidObservation as exc:
        return result("fail",str(exc))
    except (Empty,subprocess.TimeoutExpired):
        return result("unavailable","bus verifier deadline exceeded")
    except (OSError,ValueError):
        if process is not None and process.poll() not in (None,0,125):
            return result("fail","candidate exited before completing bus protocol")
        return result("unavailable","bus verifier transport unavailable")
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
                subprocess.run(["docker","rm","-f",name],stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL,timeout=15,check=False)
            if worker is not None:worker.join(timeout=2)
            process.stdout.close()
            process.stdin.close()
