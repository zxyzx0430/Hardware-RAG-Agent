"""Fail-closed evidence gate for the two bounded local engineering fixtures.

This gate measures the specified simulated HAL and synthetic carrier tasks.
It does not certify physical hardware, arbitrary shell activity or OS isolation.
The live runner requires external isolation separately.
"""
from __future__ import annotations

IDS=frozenset({"C02","C03"})


def deficiencies(case,baseline,oracle,source,durable):
    if case not in IDS:
        raise ValueError("unsupported bounded composite")
    baseline=baseline or {}
    oracle=oracle or {}
    source=source or {}
    durable=durable or {}
    problems=[]
    red,green=baseline.get("red") or {},baseline.get("green") or {}
    if red.get("status")!="fail" or green.get("status")!="pass":
        problems.append("independent red/green fixture calibration missing")
    if oracle.get("passed") is not True:
        problems.append("final independent functional oracle missing")
    if source.get("passed") is not True:
        problems.append("original source observations or diagnosis missing")
    if (durable.get("passed") is not True or not durable.get("run_id")
            or not durable.get("change_ids") or not durable.get("initial_sha256")
            or not durable.get("final_sha256")
            or type(durable.get("durable_event_count")) is not int
            or durable["durable_event_count"]<=0):
        problems.append("durable run and file-change evidence missing")
    if case=="C02":
        if any(row.get("observer")!="host_owned_bus_rpc" for row in (red,green,oracle)):
            problems.append("host-owned independent bus observations missing")
    else:
        evidence=oracle.get("compiler_evidence") or {}
        final_hashes=durable.get("final_sha256")
        if (green.get("compiler") is None or green.get("passed") is not True
                or evidence.get("passed") is not True
                or evidence.get("compiler")!=green.get("compiler")
                or not evidence.get("preprocessor_sha256")
                or not evidence.get("header_sha256")
                or not isinstance(final_hashes,dict)
                or evidence.get("header_sha256") != final_hashes.get("pins.h")):
            problems.append("actual calibrated C/C++ preprocessing evidence missing")
    return problems
