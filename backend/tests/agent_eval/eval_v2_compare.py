"""Compare two same-layer V2 receipts using explicit measurement context."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from math import isfinite
from pathlib import Path

CONTEXT_FIELDS=frozenset({
    "model_revision","embedding_revision","knowledge_snapshot",
    "runtime_config","cache_policy","resource_profile","target_toolchain",
})


def validate_context(context):
    """Require an explicit account of each comparison-relevant condition."""
    if not isinstance(context,dict) or set(context)!=CONTEXT_FIELDS:
        raise ValueError("comparison context must contain exactly: "+", ".join(sorted(CONTEXT_FIELDS)))
    for name,value in context.items():
        if not isinstance(value,str) or not value.strip() or value.strip().lower() in {"unknown","未确认","unknown version"}:
            raise ValueError("comparison context field is missing: "+name)
    return context


def observations(report):
    if "cases" in report:
        rows=report["cases"]
        keys=[row["id"] for row in rows]
        states=[row.get("status") if row.get("status") in {"pass","fail"} else "unresolved" for row in rows]
    else:
        rows=report["attempts"]
        keys=[(row["id"],row["attempt"]) for row in rows]
        states=[row.get("outcome") if row.get("outcome") in {"pass","fail"}
                and row.get("full_agent_success") is (row["outcome"]=="pass") else "unresolved" for row in rows]
    if not rows or len(keys)!=len(set(keys)):
        raise ValueError("empty or duplicate sample identities")
    return dict(zip(keys,states))


def compare(before,after):
    for key in ("evaluation_sha256","comparison_context_sha256","repeats"):
        if before.get(key) is None or before.get(key)!=after.get(key):
            raise ValueError("missing or mismatched comparison field: "+key)
    if before.get("model")!=after.get("model") or (before.get("model") is None and "attempts" in before):
        raise ValueError("missing or mismatched comparison field: model")
    if ("cases" in before)!=("cases" in after):
        raise ValueError("different evaluation layers")
    if before.get("input_unchanged") is not True or after.get("input_unchanged") is not True:
        raise ValueError("one run changed its inputs")
    if before.get("comparison_context_unchanged") is not True or after.get("comparison_context_unchanged") is not True:
        raise ValueError("one run changed its comparison context")
    if before.get("action")!=after.get("action"):
        raise ValueError("different evaluation lanes")
    if "attempts" in before:
        seed_a={(row["id"],row["attempt"]):row.get("fixture_seed") for row in before["attempts"]}
        seed_b={(row["id"],row["attempt"]):row.get("fixture_seed") for row in after["attempts"]}
        if None in seed_a.values() or seed_a!=seed_b:
            raise ValueError("fixture seeds differ or were not recorded")
    a,b=observations(before),observations(after)
    if a.keys()!=b.keys():
        raise ValueError("sample identities differ")
    transitions=Counter((a[key],b[key]) for key in a)
    pairs=[{"sample":key,"before":a[key],"after":b[key]} for key in a if a[key]!=b[key]]
    latency={}
    baseline=before.get("latency") or {}
    candidate=after.get("latency") or {}
    for metric in sorted(set(baseline)|set(candidate)):
        left,right=baseline.get(metric,{}),candidate.get(metric,{})
        row={"before_n":left.get("n"),"after_n":right.get("n"),"differences_ms":{},
             "comparison":"unpaired observed distributions"}
        if left.get("n") and left.get("n")==right.get("n"):
            for field in ("p50_ms","p90_ms","p95_ms","p99_ms"):
                old,new=left.get(field),right.get(field)
                if (type(old) in (int,float) and type(new) in (int,float)
                        and isfinite(old) and isfinite(new)):
                    row["differences_ms"][field]=new-old
        latency[metric]=row
    return {"samples":len(a),"strictly_comparable":sum(a[k]!="unresolved" and b[k]!="unresolved" for k in a),
            "unresolved_pairs":sum(a[k]=="unresolved" or b[k]=="unresolved" for k in a),
            "transitions":{f"{left}_to_{right}":count for (left,right),count in sorted(transitions.items())},
            "changes":pairs,"latency":latency,"before_product_input_sha256":before["input_sha256"],
            "after_product_input_sha256":after["input_sha256"],
            "evaluation_sha256":before["evaluation_sha256"],
            "comparison_context_sha256":before["comparison_context_sha256"],
            "context_verification":"declared by operator; provenance must be checked against environment evidence"}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before",type=Path)
    parser.add_argument("after",type=Path)
    parser.add_argument("--out",type=Path,required=True)
    args=parser.parse_args()
    result=compare(json.loads(args.before.read_text(encoding="utf-8")),
                   json.loads(args.after.read_text(encoding="utf-8")))
    with args.out.open("x",encoding="utf-8") as output:
        json.dump(result,output,ensure_ascii=False,indent=2)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
