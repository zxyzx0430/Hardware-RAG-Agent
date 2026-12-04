"""Metrics for a complete-denominator report; never impute missing measurements."""
from __future__ import annotations
from collections import Counter
from math import isfinite

PHASES=("normal","treatment","recovery")
USAGE=("prompt_tokens","completion_tokens","cached_tokens","total_tokens")


def number(value):
    return type(value) in (float,int) and isfinite(value) and value>=0


def strict_counts(attempts):
    counts=Counter()
    for row in attempts:
        outcome=row.get("outcome")
        strict=row.get("full_agent_success")
        if strict is True and outcome=="pass":counts["pass"]+=1
        elif strict is False and outcome=="fail":counts["fail"]+=1
        elif outcome=="probe_pass":counts["partial_pass"]+=1
        elif outcome in {"unavailable","not_run","skipped"}:counts[outcome]+=1
        else:counts["incomplete"]+=1
    n=len(attempts)
    measured=counts["pass"]+counts["fail"]
    return {"attempts":n,"strict_pass":counts["pass"],"strict_fail":counts["fail"],
            "strict_observed":measured,"strict_unresolved":n-measured,
            "strict_coverage":measured/n if n else None,
            "strict_success_rate_observed":counts["pass"]/measured if measured else None,
            "strict_success_rate_all":counts["pass"]/n if n and n==measured else None,
            "outcomes":dict(counts)}


def usage_fields(units):
    result={}
    for key in USAGE:
        vals=[]
        for row in units:
            usage=row.get("tokens")
            if not isinstance(usage,dict):continue
            value=usage.get(key)
            if key=="cached_tokens" and value is None:value=usage.get("cached_prompt_tokens")
            if type(value) is int and value>=0:vals.append(value)
        result[key]={"observed":len(vals),"expected":len(units),
                     "sum_observed":sum(vals) if vals else None,
                     "complete_sum":sum(vals) if vals and len(vals)==len(units) else None}
    return result


def phase_wall(run):
    timing=run.get("timing") or {}
    a,b=timing.get("chat_request_start_ms"),timing.get("chat_end_ms")
    if number(a) and number(b) and b>=a:return b-a
    return None


def phase_metrics(runs,wall_ms=None):
    # A phase with a pending approval may have multiple model calls.
    # Missing one usage record makes the total unknown, not zero.
    return {"wall_ms":wall_ms if number(wall_ms) else None,
            "rounds":len(runs),"usage":usage_fields(runs),
            "paired_tool_calls":sum(c.get("observed_call") is True and c.get("observed_result") is True
                                    for run in runs for c in run.get("calls",[]))}


def compare_phases(phases,*,basis,verified=False):
    """Descriptive deltas only when the same measurement basis exists.

    verified requires independent equivalence evidence. A caller may report
    observed timings even when causal attribution cannot be established.
    """
    if set(phases)!=set(PHASES):raise ValueError("three explicit phase records required")
    out={"measurement_basis":basis,"comparison_verified":verified is True,
         "phases":phases,"differences":{}}
    for target in ("treatment","recovery"):
        a,b=phases["normal"],phases[target]
        av,bv=a.get("wall_ms"),b.get("wall_ms")
        row={"wall_delta_ms":bv-av if number(av) and number(bv) else None,
             "wall_ratio":bv/av if number(av) and av>0 and number(bv) else None,
             "token_delta":{}}
        for name in USAGE:
            x=a.get("usage",{}).get(name,{}).get("complete_sum")
            y=b.get("usage",{}).get(name,{}).get("complete_sum")
            row["token_delta"][name]=y-x if number(x) and number(y) else None
        out["differences"][target]=row
    return out


def pressure_summary(attempts):
    result=[]
    for row in attempts:
        if not str(row.get("id","")).startswith("ST"):continue
        comparisons=[]
        # Web branches and file probes expose explicit phase records.
        sources=row.get("branches",[row])
        for item in sources:
            evidence=item.get("evidence") or {}
            phases=item.get("phases") or evidence.get("phases")
            if isinstance(phases,dict) and set(phases)==set(PHASES) and all(isinstance(p,dict) and isinstance(p.get("run"),dict) for p in phases.values()):
                data={p:phase_metrics([v["run"]],v.get("wall_ms",phase_wall(v["run"]))) for p,v in phases.items()}
                comparisons.append({"branch":item.get("fault_status",item.get("coverage_branch")),
                                    **compare_phases(data,basis="client chat wall; replay excluded")})
            measures=evidence.get("phase_measurements")
            if isinstance(measures,dict) and set(measures)==set(PHASES):
                comparisons.append({"branch":item.get("coverage_branch"),
                                    **compare_phases(measures,basis="full phase wall, including independently observed fault action")})
        # ST10 has different units: time to close and replay are separate
        # from normal completion. Compare total client wall only when both
        # intervals are available, with a clear label.
        for branch in (row.get("evidence") or {}).get("disconnect_branches",[]):
            wall=branch.get("phase_ms",{})
            close=wall.get("treatment_until_close")
            recovery=wall.get("recovery")
            normal=wall.get("normal")
            combined=wall.get("treatment_total")
            data={"normal":phase_metrics([{"tokens":branch.get("normal_usage")}],normal),
                  "treatment":phase_metrics([{"tokens":branch.get("treatment_usage")}],combined),
                  "recovery":phase_metrics([],None)}
            comparisons.append({"branch":branch["boundary"],"raw_disconnect_intervals_ms":wall,
                                **compare_phases(data,basis="normal completion vs total disconnect/reconnect client workflow; no new model request during replay")})
        result.append({"id":row["id"],"attempt":row.get("attempt"),"outcome":row.get("outcome"),
                       "comparison_count":len(comparisons),"comparisons":comparisons,
                       "strict_result":row.get("full_agent_success")})
    return result
