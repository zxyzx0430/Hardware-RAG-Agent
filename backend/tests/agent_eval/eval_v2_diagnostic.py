"""Complete-denominator diagnostic receipts; never weaken formal admission."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .eval_v2_full import LAYERS, assess_layer, run_layers


def classify(data, readiness, layer_receipts, repeats, fingerprint):
    """Classify every frozen obligation while retaining observed probe outcomes.

    A receipt must be intact and contain exactly the expected IDs/attempts before
    any of its results can count. Incomplete adapters cannot establish success.
    """
    blockers = readiness.get("adapter_blockers")
    if not isinstance(blockers, dict) or any(not isinstance(blockers.get(layer), dict) for layer in LAYERS):
        raise ValueError("complete adapter readiness required")
    result = {}
    for layer in LAYERS:
        ids = [row.id if layer == "l1" else row["id"] for row in data[layer]]
        receipt = layer_receipts.get(layer)
        rows = [] if not isinstance(receipt, dict) else receipt.get("cases" if layer == "l1" else "attempts", [])
        valid = isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
        if valid:
            keys = [row.get("id") if layer == "l1" else (row.get("id"), row.get("attempt")) for row in rows]
            expected = ids if layer == "l1" else [(case, n) for case in ids for n in range(1, repeats + 1)]
            try:
                valid = (Counter(keys) == Counter(expected) and receipt.get("input_sha256") == fingerprint
                         and receipt.get("input_unchanged") is True)
            except TypeError:
                valid = False
        output = []
        for case in ids:
            adapter = blockers[layer].get(case, "full")
            observed = [row for row in rows if isinstance(row, dict) and row.get("id") == case] if isinstance(rows, list) else []
            status = "unavailable" if receipt is None else "incomplete"
            if valid and adapter == "full":
                subset = {"input_sha256": fingerprint, "input_unchanged": True,
                          "cases" if layer == "l1" else "attempts": observed}
                try:
                    runners = {row.id: row.runner for row in data["l1"]} if layer == "l1" else None
                    status = assess_layer(layer, subset, [case], repeats, fingerprint, l1_runners=runners)
                except (KeyError, TypeError, ValueError):
                    status = "incomplete"
                if status == "incomplete" and any(row.get("outcome", row.get("status")) in {"unavailable", "not_run"} for row in observed):
                    status = "unavailable"
            outcomes=[row.get("outcome", row.get("status")) for row in observed]
            output.append({"id": case, "status": status, "adapter": adapter,
                           "observed": outcomes,
                           "observed_probe_failure": valid and "fail" in outcomes})
        result[layer] = output
    return {"status": "diagnostic", "formal_score": None, "input_sha256": fingerprint,
            "repeats": repeats, "cases": result,
            "counts": {layer: dict(Counter(row["status"] for row in rows)) for layer, rows in result.items()},
            "observed_probe_failures": [{"layer":layer,"id":row["id"]} for layer,rows in result.items()
                                        for row in rows if row["observed_probe_failure"]]}


def run_diagnostic(data, scratch: Path, options, fingerprint, readiness, environment_errors, dispatch):
    """Run existing lanes with formal environment checks, then classify all IDs.

    When environment admission fails, only offline L1 is allowed; live lanes
    remain unavailable. The caller supplies frozen options for each lane.
    """
    if options.get("repeats", 0) < 1:
        raise ValueError("positive repeats required")
    options = dict(options)
    options["l1"] = list(options["l1"])
    if environment_errors:
        # Do not accidentally run a live L1 when the environment is unverified.
        if "--url" in options["l1"] or "--live-url" in options["l1"]:
            raise ValueError("blocked environment requires offline L1 options")

    def guarded(argv):
        if environment_errors and argv[0] != "l1":
            return 2
        return dispatch(argv)

    run = run_layers(data, scratch, options, fingerprint, guarded)
    receipts = {}
    for layer, info in run["layers"].items():
        try:
            receipts[layer] = json.loads(Path(info["receipt"]).read_text(encoding="utf-8")) if info["receipt"] else None
        except (OSError, ValueError, TypeError):
            receipts[layer] = None
    report = classify(data, readiness, receipts, options["repeats"], fingerprint)
    report.update(environment_blockers=list(environment_errors), layers=run["layers"],
                  progress_receipt=run["progress_receipt"])
    return report
