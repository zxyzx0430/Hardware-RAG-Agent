"""Collect existing lane metrics without inferring missing measurements."""
from __future__ import annotations

import json
from pathlib import Path


FIELDS=("counts", "denominator", "latency", "task_latency", "suite_timing",
        "suite_wall_ms", "usage", "model_invocations", "first_failure_stage",
        "tool_call_counts", "paired_successful_tool_counts", "pressure_comparisons",
        "stability", "strict_stability")


def summarize_layers(layers, fingerprint):
    """Keep per-layer metrics separate and mark missing or altered receipts."""
    result={}
    for layer,info in layers.items():
        row={"status":info.get("status"), "wall_ms":info.get("wall_ms"),
             "receipt":info.get("receipt"), "receipt_inputs_match":False, "metrics":None}
        try:
            receipt=json.loads(Path(info["receipt"]).read_text(encoding="utf-8"))
            if (not isinstance(receipt,dict) or receipt.get("input_sha256")!=fingerprint
                    or receipt.get("input_unchanged") is not True):
                raise ValueError("receipt inputs changed")
            row["receipt_inputs_match"]=True
            row["metrics"]={key:receipt.get(key) for key in FIELDS}
        except (OSError,TypeError,ValueError,KeyError):
            pass
        result[layer]=row
    return result
