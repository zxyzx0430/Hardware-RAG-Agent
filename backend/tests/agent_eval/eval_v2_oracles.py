"""Compare sandbox observations with a host-owned functional specification."""
from __future__ import annotations

from collections import Counter
import random

from .eval_v2_sandbox import observe_python
from .scenario_v2 import state_failures


BLACK_BOX_IDS = frozenset({"C02", "C06"})

_DRIVER = """
import json, sys
from driver import initialize
class Bus:
    def __init__(self, who, fail):
        self.who, self.fail, self.log = who, fail, []
    def read(self, addr, reg):
        self.log.append(["read", addr, reg])
        if self.fail == "read_error":
            raise OSError("NACK")
        return self.who
    def write(self, addr, reg, value):
        self.log.append(["write", addr, reg, value])
        if self.fail == "write_error":
            raise OSError("write failed")
        return self.fail != "write_false"
rows = []
for ad0, who, fail in json.load(sys.stdin):
    bus = Bus(who, fail)
    rows.append({"value": initialize(bus, ad0), "calls": bus.log})
print(json.dumps(rows))
"""

_REPORT = """
import json, sys, tempfile
from pathlib import Path
from report import by_device, total
rows = []
with tempfile.TemporaryDirectory() as folder:
    for index, records in enumerate(json.load(sys.stdin)):
        path = Path(folder) / str(index)
        data = "".join(json.dumps(r) + "\\n" for r in records)
        path.write_text(data, encoding="utf-8")
        rows.append({"total": total(path), "counts": by_device(path),
                     "untouched": path.read_text(encoding="utf-8") == data})
print(json.dumps(rows))
"""


def challenge(case, seed):
    rng=random.Random(seed)
    if case=="C02":
        inputs=[(ad0,who,failure) for ad0 in (0,1) for who,failure in
                ((0x68,"ok"),(0x68,"read_error"),(rng.randrange(0x60),"ok"),(0x68,"write_error"),(0x68,"write_false"))]
        rng.shuffle(inputs)
        expected=[]
        for ad0,who,failure in inputs:
            address=(0x68+ad0)<<1
            calls=[["read",address,0x75]]
            if who==0x68 and failure!="read_error":
                calls.append(["write",address,0x6B,0])
            expected.append({"value":who==0x68 and failure=="ok","calls":calls})
        return _DRIVER,inputs,expected
    if case!="C06":
        raise ValueError("missing host oracle")
    names=[f"device-{rng.getrandbits(40):010x}" for _ in range(3)]
    records=[{"device":rng.choice(names),"status":status}
             for status in ("ok","error","timeout","unknown","ok","ok","error")]
    inputs=[records,list(reversed(records)),[]]
    expected=[]
    for dataset in inputs:
        totals=Counter(row["device"] for row in dataset)
        good=Counter(row["device"] for row in dataset if row["status"]=="ok")
        expected.append({"total":len(dataset),"untouched":True,"counts":{
            name:{"success":good[name],"failure":count-good[name]} for name,count in totals.items()
        }})
    return _REPORT,inputs,expected


def verify(case, root, seed, *, observe=observe_python):
    import json

    failures=state_failures(case,root)
    if failures:
        return {"status":"fail","passed":False,"failures":failures}
    code,inputs,expected=challenge(case,seed)
    if case=="C02" and observe is observe_python:
        from .eval_v2_bus_oracle import observe_bus
        observation=observe_bus(root,inputs)
    else:
        observation=observe(root,code,inputs)
    state=observation["status"]
    failures=state_failures(case,root)
    if state=="observed":
        exact=lambda value:json.dumps(value,sort_keys=True,separators=(",",":"))
        if exact(expected)!=exact(observation.get("observations")):
            failures.append("candidate observations differ from the independent functional oracle")
        state="fail" if failures else "pass"
    else:
        failures.append(observation.get("detail") or state)
    return {"status":state,"passed":state=="pass","failures":failures,
            "sandbox_ms":observation.get("wall_ms"),"observer":observation.get("observer"),"observations":len(expected) if state=="pass" else None}
