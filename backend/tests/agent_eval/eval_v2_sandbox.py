"""Collect candidate observations in a pinned offline container."""
from __future__ import annotations

import json
import subprocess
from threading import Thread
import time
import uuid
from pathlib import Path

IMAGE="sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535"


def observe_python(root, code, inputs, timeout=60):
    root=Path(root).resolve()
    if not root.is_dir():
        raise ValueError("missing fixture")
    name="agent-eval-"+uuid.uuid4().hex
    # Resource caps are containment limits, not performance thresholds.
    command=["docker","run","--rm","--interactive","--pull","never","--name",name,"--log-driver","none",
             "--network","none","--read-only","--cap-drop","ALL",
             "--security-opt","no-new-privileges","--pids-limit","64",
             "--memory","256m","--cpus","1",
             "--user","65534:65534","--tmpfs","/tmp:rw,noexec,nosuid,nodev,size=16m",
             "--mount",f"type=bind,source={root},target=/fixture,readonly",
             "--workdir","/fixture","--entrypoint","python",IMAGE,
             "-I","-B","-c","import sys; sys.path.insert(0, '/fixture')\n"+code]
    started=time.perf_counter()
    process=None
    output=[]
    limit=65_536

    def exchange():
        try:
            process.stdin.write(json.dumps(inputs).encode("utf-8"))
            process.stdin.close()
        except BrokenPipeError:
            pass
        output.append(process.stdout.read(limit+1))

    def remove_container():
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        subprocess.run(["docker","rm","-f",name],stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL,timeout=15,check=False)

    try:
        process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        worker=Thread(target=exchange,daemon=True)
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            raise subprocess.TimeoutExpired(command,timeout)
        payload=output[0] if output else b""
        if len(payload)>limit:
            remove_container()
            return {"status":"fail","detail":"candidate exceeded output limit",
                    "wall_ms":round((time.perf_counter()-started)*1000,3)}
        remaining=max(0.0,timeout-(time.perf_counter()-started))
        code=process.wait(timeout=remaining)
        if code==125:
            return {"status":"unavailable","detail":"Docker could not start the pinned verifier container",
                    "wall_ms":round((time.perf_counter()-started)*1000,3)}
        wall_ms=round((time.perf_counter()-started)*1000,3)
        if code:
            return {"status":"fail","detail":"candidate exited abnormally","wall_ms":wall_ms}
        try:
            observations=json.loads(payload)
        except ValueError:
            return {"status":"fail","detail":"candidate did not return structured observations","wall_ms":wall_ms}
        return {"status":"observed","observations":observations,"wall_ms":wall_ms}
    except FileNotFoundError:
        return {"status":"unavailable","passed":False,"detail":"Docker not installed","wall_ms":None}
    except subprocess.TimeoutExpired:
        remove_container()
        return {"status":"unavailable","passed":False,"detail":"container verification timed out","wall_ms":round((time.perf_counter()-started)*1000,3)}
    finally:
        if process:
            process.stdout.close()
            process.stdin.close()
