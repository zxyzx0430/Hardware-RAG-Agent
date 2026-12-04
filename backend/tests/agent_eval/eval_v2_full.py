"""Admission and complete-denominator receipts for formal V2 execution."""
from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path


LAYERS = {"l1": "l1", "l2": "l2-live", "l3": "l3-live", "l4": "l4-live"}

def combine_branches(branches):
    """Retain each independently measured failure branch and its evidence."""
    if not branches:
        raise ValueError("pressure profile requires branches")
    outcomes={row.get("outcome") for row in branches}
    if "fail" in outcomes:
        status="fail"
    elif "unavailable" in outcomes:
        status="unavailable"
    elif outcomes=={"probe_pass"}:
        status="probe_pass"
    else:
        status="incomplete"
    return {"outcome":status,"full_agent_success":None,"branches":branches}


def environment_metadata(model, repeats, prices):
    """Identify the host and requested settings without reading credentials."""
    return {
        "python_version":platform.python_version(),
        "python_executable":sys.executable,
        "platform":platform.platform(),
        "architecture":platform.machine(),
        "cpu_count":os.cpu_count(),
        "model_requested":model,
        "repeats":repeats,
        "usd_per_million":prices,
        "server_model_revision":None,
        "backend_environment_fingerprint":None,
    }


def readiness(data, bounded_l2, strict_l3, live_l3, strict_l4, live_l4, *, state_l2=frozenset(),
              l1_records=None, l1_root=None):
    """Count executable independent verifiers rather than manifest references."""
    l2 = {
        row["id"]: "full" if ((row["id"] in bounded_l2 and row["custom_live"] == [row["id"]]) or (row.get("state_live") and row["id"] in state_l2))
        else "partial" if row["legacy_live"] or row["custom_live"] or row.get("state_live") else "missing"
        for row in data["l2"]
    }
    from .eval_v2_l1_audit import inspect_record
    records = l1_records or {}
    if set(records) - {row.id for row in data["l1"]}:
        raise ValueError("L1 audit contains unknown case IDs")
    if records and l1_root is None:
        raise ValueError("L1 audit root required")
    reviews = {row.id: inspect_record(row, l1_root, records.get(row.id)) for row in data["l1"]}
    verifier_status = {
        "l1": {case: "full" if review.get("status") == "current" and review.get("verdict") == "full"
               else "partial" for case, review in reviews.items()},
        "l2": l2,
        "l3": {row["id"]: "full" if row["id"] in strict_l3 else "partial" if row["id"] in live_l3 else "missing"
               for row in data["l3"]},
        "l4": {row["id"]: "full" if row["id"] in strict_l4 else "partial" if row["id"] in live_l4 else "missing"
               for row in data["l4"]},
    }
    blockers = {
        layer: {case: state for case, state in cases.items() if state != "full"}
        for layer, cases in verifier_status.items()
    }
    return {
        "adapters_ready": all(verifier_status.values()) and not any(blockers.values()),
        "layers": {layer: dict(Counter(cases.values())) for layer, cases in verifier_status.items()},
        "adapter_blockers": blockers,
        "l1_audit": reviews,
    }


def assess_layer(layer, receipt, ids, repeats, fingerprint, *, l1_runners=None):
    if receipt is None:
        return "incomplete"
    if receipt.get("input_sha256") != fingerprint or receipt.get("input_unchanged") is not True:
        return "incomplete"
    if layer == "l1":
        rows = receipt["cases"]
        observed = Counter(row["id"] for row in rows)
        expected = Counter(ids)
        states = [row["status"] for row in rows]
        for row in rows:
            if l1_runners is not None and row.get("runner") != l1_runners.get(row["id"]):
                return "incomplete"
            if row.get("runner")=="live":
                attempts=row.get("attempts",[])
                if len(attempts)!=repeats or any(type(attempt.get("passed")) is not bool for attempt in attempts):
                    return "incomplete"
                if row["status"]=="pass" and not all(attempt["passed"] for attempt in attempts):
                    return "incomplete"
    else:
        rows = receipt["attempts"]
        observed = Counter((row["id"], row["attempt"]) for row in rows)
        expected = Counter((case, attempt) for case in ids for attempt in range(1, repeats + 1))
        states = [row["outcome"] if type(row.get("full_agent_success")) is bool else "incomplete" for row in rows]
        if any(state in {"pass","fail"} and row["full_agent_success"] != (state == "pass")
               for state,row in zip(states,rows)):
            return "incomplete"
    if observed != expected or not states or any(state not in {"pass","fail"} for state in states):
        return "incomplete"
    return "fail" if "fail" in states else "pass"


def run_layers(data, scratch: Path, options, fingerprint, dispatch, resume_progress=None):
    """Call each existing runner with the approved inputs and retain its receipt."""
    started=time.perf_counter()
    from . import eval_v2_checkpoint
    l1_runners={row.id: getattr(row, "runner", None) for row in data["l1"]}
    config={"fingerprint":fingerprint,"options":options,
            "ids":{layer:[row.id if layer=="l1" else row["id"] for row in data[layer]] for layer in LAYERS}}
    if resume_progress:
        progress=Path(resume_progress).resolve(strict=True)
        if not progress.is_file() or not progress.is_relative_to(scratch.resolve()):
            raise ValueError("full checkpoint must be inside scratch")
        state=json.loads(progress.read_text(encoding="utf-8"))
        if state.get("schema")!=1 or state.get("config")!=config or state.get("config_sha256")!=eval_v2_checkpoint.config_hash(config):
            raise ValueError("full checkpoint configuration changed")
        report_root=progress.parent
        layers=state.get("layers")
        if not isinstance(layers,dict) or set(layers)-set(LAYERS):
            raise ValueError("invalid completed layer checkpoint")
        inflight=state.get("in_flight")
        if inflight is not None:
            if inflight not in LAYERS or inflight in layers:
                raise ValueError("invalid in-flight layer")
            layers[inflight]={"status":"incomplete","returncode":2,"error":"interrupted",
                              "expected_cases":len(config["ids"][inflight]),"receipt":None,"wall_ms":None}
        for layer,row in layers.items():
            receipt_path=Path(row["receipt"]) if row.get("receipt") else None
            if receipt_path is not None:
                if not receipt_path.resolve().is_relative_to(report_root.resolve()):
                    raise ValueError("layer receipt outside checkpoint directory")
                receipt=json.loads(receipt_path.read_text(encoding="utf-8"))
                row["status"]=assess_layer(layer,receipt,config["ids"][layer],options["repeats"],fingerprint,
                                           l1_runners=l1_runners if layer == "l1" else None)
                if (row["status"]=="pass" and row["returncode"]!=0) or (row["status"]=="fail" and row["returncode"]!=1):
                    row["status"]="incomplete"
            else:
                row["status"]="incomplete"
    else:
        report_root=Path(tempfile.mkdtemp(prefix="pinproof-v2-full-",dir=scratch))
        progress=report_root/"progress.json"
        layers={}

    def checkpoint(in_flight):
        temporary=progress.with_name(progress.name+".tmp")
        payload={"schema":1,"config":config,"config_sha256":eval_v2_checkpoint.config_hash(config),
                 "layers":layers,"in_flight":in_flight}
        with temporary.open("w",encoding="utf-8") as file:
            json.dump(payload,file,ensure_ascii=False,indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary,progress)

    checkpoint(None)
    print("full checkpoint",str(progress),flush=True)
    for layer, action in LAYERS.items():
        if layer in layers:
            continue
        checkpoint(layer)
        layer_start=time.perf_counter()
        path=report_root/f"{layer}.json"
        error=None
        try:
            returncode=dispatch([action,"--out",str(path),*options[layer]])
        except Exception as exc:
            returncode=2
            error=type(exc).__name__
        except SystemExit:
            returncode=2
            error="SystemExit"
        ids=[row.id if layer=="l1" else row["id"] for row in data[layer]]
        try:
            receipt=json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
            state=assess_layer(layer,receipt,ids,options["repeats"],fingerprint,
                               l1_runners=l1_runners if layer == "l1" else None)
        except (KeyError,TypeError,ValueError,OSError) as exc:
            state="incomplete"
            error=type(exc).__name__
        if (state=="pass" and returncode!=0) or (state=="fail" and returncode!=1):
            state="incomplete"
        layers[layer]={"status":state,"returncode":returncode,"error":error,
                       "expected_cases":len(ids),"receipt":str(path) if path.is_file() else None,
                       "wall_ms":round((time.perf_counter()-layer_start)*1000,3)}
        checkpoint(None)
    statuses={row["status"] for row in layers.values()}
    state="incomplete" if "incomplete" in statuses else "fail" if "fail" in statuses else "pass"
    return {"status":state,"input_sha256":fingerprint,"repeats":options["repeats"],"layers":layers,
            "progress_receipt":str(progress),
            "wall_ms":round((time.perf_counter()-started)*1000,3)}
