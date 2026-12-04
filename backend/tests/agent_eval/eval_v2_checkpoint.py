"""Durable checkpoints for completed attempts; never replay an interrupted action."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def config_hash(config):
    raw=json.dumps(config,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def save(path, *, config, attempts, in_flight=None):
    path=Path(path)
    payload={"schema":1,"config":config,"config_sha256":config_hash(config),
             "attempts":attempts,"in_flight":in_flight}
    tmp=path.with_name(path.name+".tmp")
    with tmp.open("w",encoding="utf-8") as file:
        json.dump(payload,file,ensure_ascii=False,indent=2,default=str)
        file.flush()
        os.fsync(file.fileno())
    os.replace(tmp,path)


def load(path, *, config):
    payload=json.loads(Path(path).read_text(encoding="utf-8"))
    if (payload.get("schema")!=1 or payload.get("config")!=config
            or payload.get("config_sha256")!=config_hash(config)):
        raise ValueError("checkpoint does not match frozen run configuration")
    attempts=payload.get("attempts")
    if not isinstance(attempts,list):
        raise ValueError("invalid checkpoint attempts")
    allowed={(case,n) for case in config["requested"] for n in range(1,config["repeats"]+1)}
    seen=set()
    for item in attempts:
        if not isinstance(item,dict):
            raise ValueError("invalid attempt")
        if type(item.get("attempt")) is not int:
            raise ValueError("invalid attempt number")
        key=(item.get("id"),item.get("attempt"))
        if key not in allowed or key in seen or not isinstance(item.get("outcome"),str):
            raise ValueError("duplicate or unknown checkpoint attempt")
        seen.add(key)
    flight=payload.get("in_flight")
    if flight is not None:
        if not isinstance(flight,dict):
            raise ValueError("invalid in-flight checkpoint")
        if type(flight.get("attempt")) is not int:
            raise ValueError("invalid in-flight attempt number")
        key=(flight.get("id"),flight.get("attempt"))
        if key not in allowed or key in seen:
            raise ValueError("duplicate or unknown in-flight attempt")
        attempts.append({**flight,"outcome":"unavailable","full_agent_success":None,
                         "reason":"interrupted attempt was not replayed; its state requires independent inspection"})
    return attempts
