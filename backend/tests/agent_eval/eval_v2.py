"""Single evaluation entry point: inventory, framework checks and explicit evidence lanes."""
from __future__ import annotations
import argparse
import json
import hashlib
import os
import tempfile
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from . import golden, scenario_v2, scenario_v2_protocols, capability_v2, eval_v2_live
from .golden_live import LIVE_IDS, REGRESSION_IDS, KNOWLEDGE_PROBES, run_live_case
from . import scenario_v2_components, scenario_v2_firmware, scenario_v2_stateful
from . import eval_v2_pressure, eval_v2_web_pressure, eval_v2_fixture_pressure
from . import eval_v2_checkpoint
from .eval_v2_compare import validate_context
from . import eval_v2_memory_scope
from .eval_v2_resources import ProcessSampler
from . import eval_v2_oracles, eval_v2_server_fault_probes, eval_v2_stream_live, eval_v2_measurements, eval_v2_runtime_launcher, eval_v2_undo_probe, eval_v2_admission
from . import eval_v2_full, eval_v2_state_probes, eval_v2_rag_probes, eval_v2_advanced_probes, eval_v2_lifecycle_probes, scenario_v2_target_build, scenario_v2_integrated_mcp, scenario_v2_device_live, eval_v2_run_probes, eval_v2_external_probes, eval_v2_media_probes, eval_v2_history_probes, eval_v2_hardware_probes
from .eval_v2_freeze import freeze_inputs, require_frozen, evaluation_fingerprint
from .eval_v2_inventory import check_contracts
from .golden_timing import latency_summary

HERE=Path(__file__).resolve().parent
CAP=HERE/"capability_v2.json"
PRESSURE_PROBES={"ST10":eval_v2_live.run_stream_pressure,"ST17":eval_v2_web_pressure.run_web_failures}


def inventory():
    version,l1=golden.load_ledger()
    l2=json.loads(CAP.read_text(encoding="utf-8"))["cases"]
    catalog=scenario_v2.validate()
    protocols=scenario_v2_protocols.load()
    l1_coverage=check_contracts(l1,scenario_v2.ROOT)
    ids=[c.id for c in l1]+[r["id"] for r in l2+catalog["l3"]+catalog["l4"]]
    if len(ids)!=len(set(ids)):
        raise ValueError("duplicate cross-layer ID")
    l3_ids={r["id"] for r in catalog["l3"]}
    l2_ids={r["id"] for r in l2}
    for row in catalog["l3"] + catalog["l4"]:
        refs=row.get("coverage", ())
        if isinstance(refs,list) and not set(refs) <= l2_ids | l3_ids:
            raise ValueError("unknown coverage reference: "+row["id"])
    for row in l2:
        if row.get("state_live") and row["id"] not in eval_v2_state_probes.IDS|eval_v2_rag_probes.IDS|eval_v2_advanced_probes.IDS|eval_v2_lifecycle_probes.IDS|scenario_v2_device_live.IDS|eval_v2_run_probes.IDS|eval_v2_external_probes.IDS|eval_v2_media_probes.IDS|eval_v2_history_probes.IDS|eval_v2_hardware_probes.IDS|eval_v2_undo_probe.IDS:
            raise ValueError("unknown stateful probe: "+row["id"])
        for name in row["legacy_live"]:
            if name not in LIVE_IDS|REGRESSION_IDS|set(KNOWLEDGE_PROBES):
                raise ValueError("unknown legacy live probe: "+name)
        for name in row["custom_live"]:
            if name not in capability_v2.CUSTOM_IDS:
                raise ValueError("unknown custom live probe: "+name)
        for name in row["composite_refs"]:
            if name not in l3_ids:
                raise ValueError("unknown composite reference: "+name)
        for name in row["component_targets"]:
            file,_,node=name.partition("::")
            path=scenario_v2.BACKEND/file
            if not path.is_file():
                raise ValueError("missing test: "+name)
            if node and ("def "+node+"(") not in path.read_text(encoding="utf-8"):
                raise ValueError("missing test selector: "+name)
    tools={t for row in l2 for t in row["tools"]}
    tool_matrix={
        tool: [{"obligation":row["id"],"adapter_status":row["capability_status"],
                "evidence":"manifest_mapping"} for row in l2 if tool in row["tools"]]
        for tool in sorted(tools)
    }
    return {"ledger":version,"l1":l1,"l2":l2,"l3":catalog["l3"],"l4":catalog["l4"],
            "l1_coverage":l1_coverage,"protocols":protocols,"tools":sorted(tools),
            "tool_matrix":tool_matrix,
            "pressure_evidence":eval_v2_pressure.catalog(catalog["l4"],scenario_v2.BACKEND)}


def plan(data):
    counts=Counter(r["capability_status"] for r in data["l2"])
    readiness=full_readiness(data)
    return {"l1":{"registered":len(data["l1"]),"lanes":dict(Counter(r.runner for r in data["l1"])),**data["l1_coverage"]},
            "l2":{"obligations":len(data["l2"]),"mapped_tool_names":len(data["tools"]),
                  "custom_fixtures":len(capability_v2.CUSTOM_IDS),
                  "bounded_oracles":sorted(capability_v2.BOUNDED_LIVE_ORACLES),
                  "state_bound_oracles":sorted(eval_v2_state_probes.STRICT_IDS|eval_v2_undo_probe.STRICT_IDS),
                  "rag_bound_oracles":sorted(eval_v2_rag_probes.STRICT_IDS),
                  "advanced_bound_oracles":sorted(eval_v2_advanced_probes.STRICT_IDS),
                  "lifecycle_bound_oracles":sorted(eval_v2_lifecycle_probes.STRICT_IDS),
                  "memory_scope_oracles":sorted(eval_v2_memory_scope.STRICT_IDS),
                  "history_bound_oracles":sorted(eval_v2_history_probes.STRICT_IDS),
                  "adapter_status":dict(counts)},
            "l3":{"scenarios":len(data["l3"]),"fixture_oracles":len(scenario_v2.FIXTURES),"firmware_host_oracles":len(scenario_v2_firmware.IDS),"stateful_adapters":len(scenario_v2_stateful.IDS),"sandbox_observation_oracles":sorted(eval_v2_oracles.BLACK_BOX_IDS),"full_scenario_verifiers":len(eval_v2_live.STRICT_COMPOSITES|scenario_v2_stateful.STRICT_IDS)},
            "l4":{"profiles":len(data["l4"]),"component_mapped":len(data["l4"]),
                  "supplemental_fixture_pairs":list(eval_v2_live.PAIRS),
                  "server_fault_adapters":sum(r["adapter_status"]=="ready" for r in data["pressure_evidence"]),
                  "server_fault_branch_ids":sorted(eval_v2_server_fault_probes.IDS),
                  "branch_probe_ids":sorted(set(PRESSURE_PROBES)|eval_v2_fixture_pressure.IDS|eval_v2_rag_probes.PRESSURE_IDS|eval_v2_advanced_probes.PRESSURE_IDS|eval_v2_server_fault_probes.IDS)},
            "readiness":"ready" if readiness["adapters_ready"] else "incomplete",
            "strict_coverage":readiness}


def full_readiness(data):
    from .eval_v2_l1_audit import load_records
    live_l3=eval_v2_live.READY_COMPOSITES|scenario_v2_stateful.IDS|scenario_v2_target_build.IDS|scenario_v2_integrated_mcp.IDS|{'C11'}
    strict_l4={row["id"] for row in data["pressure_evidence"] if row["adapter_status"]=="ready"}
    return eval_v2_full.readiness(data,capability_v2.BOUNDED_LIVE_ORACLES,
                                  eval_v2_live.STRICT_COMPOSITES|scenario_v2_stateful.STRICT_IDS,live_l3,strict_l4,set(PRESSURE_PROBES)|eval_v2_fixture_pressure.IDS|eval_v2_rag_probes.PRESSURE_IDS|eval_v2_advanced_probes.PRESSURE_IDS|eval_v2_server_fault_probes.IDS,
                                  state_l2=eval_v2_undo_probe.STRICT_IDS|eval_v2_state_probes.STRICT_IDS|eval_v2_rag_probes.STRICT_IDS|eval_v2_advanced_probes.STRICT_IDS|eval_v2_lifecycle_probes.STRICT_IDS|eval_v2_memory_scope.STRICT_IDS|eval_v2_history_probes.STRICT_IDS,
                                  l1_records=load_records(scenario_v2.ROOT), l1_root=scenario_v2.ROOT)


def full_environment_errors(args):
    errors=[]
    if not args.url:
        errors.append("dedicated backend URL required")
    if not args.externally_isolated:
        errors.append("dedicated OS-isolated backend and simulator ownership must be confirmed")
    if not args.knowledge_kb_id:
        errors.append("preflighted knowledge fixture ID required")
    if not args.fault_url or not args.fault_control_dir or (args.url and args.fault_url.rstrip("/").removesuffix("/api")==args.url.rstrip("/").removesuffix("/api")):
        errors.append("separate fault runtime and private control directory required")
    errors.extend(eval_v2_admission.instance_errors(args.url,args.fault_url,args.fresh_memory_url,args.c07_memory_url))
    try:
        from . import eval_v2_sdk_volume
        image=scenario_v2_target_build.image_id()
        eval_v2_admission.image_receipt(image)
        sdk=eval_v2_sdk_volume.config(args.scratch) if args.scratch is not None else None
        if sdk:eval_v2_sdk_volume.verify(sdk,image)
        identity={key:sdk[key] for key in ("volume","lock_sha256")} if sdk else None
        eval_v2_admission.firmware_smoke_receipt(image,getattr(args,"firmware_smoke_receipt",None),
                                                 forbidden_roots=(args.scratch,scenario_v2.ROOT),sdk_identity=identity)
    except (OSError,TypeError,ValueError):errors.append("pinned offline target toolchain and matching successful smoke receipt required")
    try:
        eval_v2_rag_probes.config_from_env()
    except ValueError:
        errors.append("explicit disposable embedding configuration required (PINPROOF_EVAL_EMBEDDING_MODEL/BASE_URL)")
    if (len(args.fresh_memory_url)!=args.repeats or len(set(args.fresh_memory_url))!=args.repeats
            or args.url in args.fresh_memory_url):
        errors.append("one distinct empty-memory backend URL required per repeat")
    if (len(args.c07_memory_url)!=args.repeats or len(set(args.c07_memory_url))!=args.repeats
            or set(args.c07_memory_url) & {args.url,*args.fresh_memory_url}):
        errors.append("C07 needs its own empty-memory backend per repeat, separate from L2")
    if args.scratch is None or args.scratch.resolve().is_relative_to(scenario_v2.ROOT):
        errors.append("disposable scratch outside the source checkout required")
    if args.scratch is not None:
        if args.scratch.exists() and not args.scratch.is_dir():
            errors.append("scratch path is not a directory")
        for url in (args.url,args.fault_url,*args.fresh_memory_url,*args.c07_memory_url):
            if url and args.externally_isolated:
                try:
                    eval_v2_live.guard(url,args.scratch,args.externally_isolated)
                except ValueError as exc:
                    errors.append(str(exc))
    # Do not contact any backend until all static constraints are met and
    # the operator has explicitly attested external isolation.
    if not errors:
        try:eval_v2_admission.fault_receipt(args.fault_url,args.fault_control_dir,args.scratch)
        except Exception:errors.append("dedicated fault runtime live identity or private control not verified")
    return list(dict.fromkeys(errors))


def write(path,value):
    if path is None:
        return
    path=Path(path).resolve()
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():
        raise ValueError("refusing to overwrite an existing report")
    with path.open("x",encoding="utf-8") as f:
        json.dump(value,f,ensure_ascii=False,indent=2,default=str)


def summarize_live(attempts, repeats, prices):
    units=[]
    task_timings=[]
    failures=Counter()
    strict=[]
    for attempt in attempts:
        strict.append({"case_id":attempt["id"],"attempt":attempt.get("attempt"),"passed":attempt.get("full_agent_success") is True,
                       "error":"" if attempt["outcome"] in {"pass","fail"} and attempt.get("full_agent_success") is not None
                       else "transport: incomplete evidence"})
        # Multi-branch pressure profiles retain each branch's actual runs.
        # Flatten only the explicit branch receipts, not arbitrary nested data.
        results=[]
        for item in attempt.get("probes",[attempt]):
            results.extend(item.get("branches",[item]))
        for result in results:
            evidence=result.get("first_failure")
            if evidence:
                failures[evidence["stage"]]+=1
            if "wall_ms" in result:
                task_timings.append({"timing":{"total_ms":result["wall_ms"],"stages":{
                    name:{"duration_ms":duration} for name,duration in result.get("stage_ms",{}).items()
                }}})
            for phase in result.get("phases",{}).values():
                if isinstance(phase,dict) and isinstance(phase.get("run"),dict):
                    units.append(phase["run"])
                if isinstance(phase,dict) and "wall_ms" in phase:
                    task_timings.append({"timing":{"total_ms":phase["wall_ms"]}})
            rounds=result.get("runs")
            if rounds is None:
                if "timing" in result:
                    units.append(result)
                continue
            units.extend(rounds)
    for unit in units:
        unit.setdefault("tokens",None)
    golden._add_costs(units,prices)
    usage_totals={"prompt_tokens":0,"completion_tokens":0,"cached_tokens":0,"total_tokens":0}
    measured_usage=0
    costs=[]
    tool_counts=Counter()
    successful_tool_counts=Counter()
    model_calls=0
    model_timing_rounds=0
    unfinished_model_calls=0
    unknown_cost=0
    for unit in units:
        model_timing=unit.get("model_timing")
        if isinstance(model_timing,dict) and isinstance(model_timing.get("calls"),list):
            if model_timing.get("callback_configured") is True:
                model_timing_rounds+=1
            model_calls+=len(model_timing["calls"])
            unfinished_model_calls+=sum(call.get("status")=="incomplete" for call in model_timing["calls"])
        for call in unit.get("calls",[]):
            if call.get("observed_call") is True and call.get("tool"):
                tool_counts[call["tool"]]+=1
                if call.get("observed_result") is True and call.get("success") is True:
                    successful_tool_counts[call["tool"]]+=1
        usage=unit.get("tokens")
        if isinstance(usage,dict):
            measured_usage+=1
            for name in usage_totals:
                value=usage.get(name)
                if type(value) is int and value>=0:
                    usage_totals[name]+=value
        if unit.get("cost_usd") is None:
            unknown_cost+=1
        else:
            costs.append(unit["cost_usd"])
    return {"denominator":eval_v2_measurements.strict_counts(attempts),
            "pressure_comparisons":eval_v2_measurements.pressure_summary(attempts),
            "usd_per_million":prices,"timed_rounds":len(units),
            "latency":latency_summary(units),"task_latency":latency_summary(task_timings),
            "first_failure_stage":dict(failures),
            "tool_call_counts":dict(tool_counts),"paired_successful_tool_counts":dict(successful_tool_counts),
            "model_invocations":{"observed":model_calls if model_timing_rounds or model_calls else None,
                                 "unfinished":unfinished_model_calls if model_timing_rounds or model_calls else None,
                                 "observed_rounds":model_timing_rounds,"total_rounds":len(units)},
            "usage":{"reported_rounds":measured_usage,"total_rounds":len(units),"partial_token_sums":{k:v["sum_observed"] for k,v in eval_v2_measurements.usage_fields(units).items()},
                     "token_field_coverage":eval_v2_measurements.usage_fields(units),
                     "estimated_cost_usd":sum(costs) if costs else None,
                     "costed_rounds":len(costs),"unpriced_or_unmeasured_rounds":unknown_cost},
            "strict_stability":golden._stability(strict,repeats)}


def main(argv=None):
    started=time.perf_counter()
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["plan","list","freeze","preflight","runtime-preflight","full-check","full","diagnostic","l1","l2-live","l2-components",
                                    "l3-live","l4-live","l4-components","fixture-pairs"])
    p.add_argument("--ids",nargs="+")
    p.add_argument("--scratch",type=Path,required=False)
    p.add_argument("--out",type=Path)
    p.add_argument("--url")
    p.add_argument("--fault-url",help="Separate disposable fault-runtime URL")
    p.add_argument("--fault-control-dir",type=Path,help="Host-owned fault-runtime control directory")
    p.add_argument("--model",default="Text")
    p.add_argument("--seed",type=int,default=1)
    p.add_argument("--repeats",type=int,default=1)
    p.add_argument("--knowledge-kb-id")
    p.add_argument("--fresh-memory-url",action="append",default=[])
    p.add_argument("--c07-memory-url",action="append",default=[])
    p.add_argument("--frozen-sha256")
    p.add_argument("--usd-per-million",type=float,nargs=3)
    p.add_argument("--compiler",type=Path)
    p.add_argument("--firmware-smoke-receipt",type=Path,help="Independent no-model target build smoke report for the pinned image")
    p.add_argument("--sandbox-preflight",action="store_true",help="Exercise container oracles using trusted fixture originals and references")
    p.add_argument("--externally-isolated",action="store_true")
    p.add_argument("--require-complete",action="store_true")
    p.add_argument("--resume-progress",type=Path,help="Resume a live lane checkpoint without replaying in-flight work")
    p.add_argument("--resource-pid",type=int,action="append",default=[],help="Local backend PID to sample during the full run")
    p.add_argument("--comparison-context",type=Path,help="JSON experiment context, whose digest is retained for later comparisons")
    args=p.parse_args(argv)
    if args.resume_progress and args.action not in {"full","l2-live","l3-live","l4-live","fixture-pairs"}:
        p.error("--resume-progress applies to a full run or one live lane")
    if args.resource_pid and (args.action!="full" or any(pid<=0 for pid in args.resource_pid)):
        p.error("--resource-pid accepts positive local process IDs for a full run")
    if args.repeats<1:
        p.error("positive repeats required")
    if args.usd_per_million and any(not 0 <= price < float("inf") for price in args.usd_per_million):
        p.error("prices must be finite and nonnegative")
    data=inventory()
    status=plan(data)
    if args.action=="plan":
        print(json.dumps(status,ensure_ascii=False,indent=2))
        write(args.out,status)
        return 2 if args.require_complete and status["readiness"]!="ready" else 0
    if args.action=="list":
        for layer in ("l1","l2","l3","l4"):
            print(layer)
            for row in data[layer]:
                print(row.id,row.runner,row.target) if layer=="l1" else print(row["id"],row["title"])
        write(args.out,{**data,"l1":[asdict(row) for row in data["l1"]]})
        return 0
    if args.action=="freeze":
        snapshot=freeze_inputs(scenario_v2.ROOT)
        write(args.out,{**snapshot,"inventory":status})
        print(snapshot["sha256"])
        return 0
    if args.action=="runtime-preflight":
        if args.scratch is None or args.out is None:
            p.error("--scratch and --out required")
        if args.out.exists():
            p.error("refusing to overwrite report")
        before=freeze_inputs(scenario_v2.ROOT)["sha256"]
        report=eval_v2_runtime_launcher.run(args.scratch)
        report.update(input_sha256=before,input_unchanged=freeze_inputs(scenario_v2.ROOT)["sha256"]==before)
        write(args.out,report)
        print(json.dumps(report,ensure_ascii=False,indent=2))
        return 0 if report["status"]=="pass" and report["input_unchanged"] else 2
    if args.action in {"full-check","full"}:
        if args.ids:
            p.error("full-suite commands do not accept a subset of IDs")
        prep=full_readiness(data)
        prep["environment_blockers"]=full_environment_errors(args)
        prep["ready_for_full_run"]=prep["adapters_ready"] and not prep["environment_blockers"]
        if args.action=="full-check":
            print(json.dumps(prep,ensure_ascii=False,indent=2))
            write(args.out,prep)
            return 0 if prep["ready_for_full_run"] else 2
        if not prep["ready_for_full_run"]:
            report={"status":"blocked","formal_layers_started":0,**prep}
            print(json.dumps(report,ensure_ascii=False,indent=2))
            write(args.out,report)
            return 2
    if args.scratch is None or args.out is None:
        p.error("--scratch and --out required")
    scratch=args.scratch.resolve()
    if scratch.is_relative_to(scenario_v2.ROOT):
        p.error("scratch must be outside source checkout")
    if args.out.resolve().is_relative_to(scenario_v2.ROOT):
        p.error("report must be outside source checkout")
    snapshot=freeze_inputs(scenario_v2.ROOT)
    comparison_digest=None
    if args.comparison_context:
        try:
            context=json.loads(args.comparison_context.read_text(encoding="utf-8"))
            validate_context(context)
            comparison_digest=eval_v2_checkpoint.config_hash(context)
        except (OSError,ValueError,TypeError) as exc:
            p.error("invalid comparison context: "+str(exc))
    def comparison_unchanged():
        if args.comparison_context is None:
            return True
        try:
            current=json.loads(args.comparison_context.read_text(encoding="utf-8"))
            return isinstance(current,dict) and eval_v2_checkpoint.config_hash(current)==comparison_digest
        except (OSError,ValueError,TypeError):
            return False
    if args.action!="preflight":
        try:
            require_frozen(args.frozen_sha256,snapshot)
        except ValueError as exc:
            p.error(str(exc))
    if args.out.exists():
        p.error("report already exists; select a new output path")
    if args.action=="diagnostic":
        from . import eval_v2_diagnostic
        if args.ids:
            p.error("diagnostic preserves the full frozen inventory")
        scratch.mkdir(parents=True,exist_ok=True)
        blockers=full_environment_errors(args)
        common=["--scratch",str(scratch),"--model",args.model,"--repeats",str(args.repeats),
                "--seed",str(args.seed),"--frozen-sha256",snapshot["sha256"]]
        if not blockers:
            common.extend(["--url",args.url,"--externally-isolated"])
        if args.usd_per_million is not None:
            common.extend(["--usd-per-million",*map(str,args.usd_per_million)])
        if args.comparison_context:
            common.extend(["--comparison-context",str(args.comparison_context.resolve())])
        l2=list(common); l3=list(common); l4=list(common)
        if not blockers:
            l2.extend(["--knowledge-kb-id",args.knowledge_kb_id])
            for url in args.fresh_memory_url:l2.extend(["--fresh-memory-url",url])
            for url in args.c07_memory_url:l3.extend(["--c07-memory-url",url])
            fault=["--fault-url",args.fault_url,"--fault-control-dir",str(args.fault_control_dir)]
            l2.extend(fault);l3.extend(fault);l4.extend(fault)
        options={"l1":common,"l2":l2,"l3":l3,"l4":l4,"repeats":args.repeats}
        report=eval_v2_diagnostic.run_diagnostic(data,scratch,options,snapshot["sha256"],
                                                 full_readiness(data),blockers,main)
        report["comparison_context_unchanged"]=comparison_unchanged()
        if not report["comparison_context_unchanged"]:report["status"]="incomplete"
        write(args.out,report)
        print(json.dumps(report,ensure_ascii=False,indent=2))
        return 2
    if args.action=="full":
        from . import eval_v2_report
        scratch.mkdir(parents=True,exist_ok=True)
        common=["--scratch",str(scratch),"--url",args.url,"--model",args.model,
                "--repeats",str(args.repeats),"--seed",str(args.seed),"--externally-isolated",
                "--frozen-sha256",snapshot["sha256"],"--require-complete"]
        if args.usd_per_million is not None:
            common.extend(["--usd-per-million",*map(str,args.usd_per_million)])
        if args.comparison_context:
            common.extend(["--comparison-context",str(args.comparison_context.resolve())])
        l2_options=[*common,"--knowledge-kb-id",args.knowledge_kb_id]
        for url in args.fresh_memory_url:
            l2_options.extend(["--fresh-memory-url",url])
        l3_options=list(common)
        for url in args.c07_memory_url:
            l3_options.extend(["--c07-memory-url",url])
        fault_options=["--fault-url",args.fault_url,"--fault-control-dir",str(args.fault_control_dir)]
        options={**dict.fromkeys(eval_v2_full.LAYERS,common),"l2":[*l2_options,*fault_options],"l3":[*l3_options,*fault_options],"l4":[*common,*fault_options],"repeats":args.repeats}
        with ProcessSampler(args.resource_pid) as resource_sampler:
            report=eval_v2_full.run_layers(data,scratch,options,snapshot["sha256"],main,args.resume_progress)
        report["resources"]=resource_sampler.report()
        report["layer_metrics"]=eval_v2_report.summarize_layers(report["layers"],snapshot["sha256"])
        report["environment"]=eval_v2_full.environment_metadata(args.model,args.repeats,args.usd_per_million)
        report["evaluation_sha256"]=evaluation_fingerprint(snapshot)
        report["comparison_context_sha256"]=comparison_digest
        report["comparison_context_unchanged"]=comparison_unchanged()
        if not report["comparison_context_unchanged"]:
            report["status"]="incomplete"
        write(args.out,report)
        print(json.dumps(report,ensure_ascii=False,indent=2))
        return {"pass":0,"fail":1,"incomplete":2}[report["status"]]
    if args.fresh_memory_url and (args.action!="l2-live" or len(args.fresh_memory_url)!=args.repeats
                                  or len(set(args.fresh_memory_url))!=args.repeats
                                  or args.url in args.fresh_memory_url):
        p.error("provide one distinct dedicated memory instance per L2 repeat")
    if args.c07_memory_url and (args.action!="l3-live" or len(args.c07_memory_url)!=args.repeats
                               or len(set(args.c07_memory_url))!=args.repeats
                               or args.url in args.c07_memory_url):
        p.error("provide one distinct dedicated C07 memory instance per repeat")
    scratch.mkdir(parents=True,exist_ok=True)
    os.environ.update({"TEMP":str(scratch),"TMP":str(scratch),"TMPDIR":str(scratch)})
    if args.action=="preflight":
        report=scenario_v2_protocols.preflight(scratch)
        results=scenario_v2.selftest()
        firmware=scenario_v2_firmware.selftest(args.compiler,scratch) if args.compiler else []
        fixture_checks=[]
        sandbox_checks=[]
        with tempfile.TemporaryDirectory(prefix="pinproof-fixture-check-",dir=scratch) as temporary:
            base=Path(temporary)
            for probe in sorted(capability_v2.CUSTOM_IDS):
                root=base/probe
                spec=capability_v2.prepare(probe,root,args.seed)
                fixture_checks.append({"id":probe,"turns":len(spec["turns"]),"fixture":capability_v2.snapshot(root)})
            if args.sandbox_preflight:
                for case,filename in (("C02","driver.py"),("C06","report.py")):
                    root=scenario_v2.prepare(case,base/case)
                    red=eval_v2_oracles.verify(case,root,args.seed)
                    (root/filename).write_text(scenario_v2.REFERENCE[case],encoding="utf-8")
                    green=eval_v2_oracles.verify(case,root,args.seed)
                    sandbox_checks.append({"id":case,"red":red,"green":green})
        sandbox_ok=all(row["red"]["status"]=="fail" and row["green"]["status"]=="pass" for row in sandbox_checks)
        receipt={"inventory":status,"input_sha256":snapshot["sha256"],"fixture_preflight":report,
                 "capability_fixtures":fixture_checks,"oracle_checks":results,
                 "firmware_checks":firmware,"sandbox_checks":sandbox_checks,"full_agent_runs":0}
        write(args.out,receipt)
        print(json.dumps({"l2_fixtures":len(fixture_checks),"l3_fixtures":len(report["cases"]),
                          "oracles":len(results),"sandbox_oracles":len(sandbox_checks),"full_agent_runs":0}))
        return 0 if sandbox_ok else 2
    if args.action=="l1":
        with tempfile.TemporaryDirectory(prefix="pinproof-l1-receipt-",dir=scratch) as temporary:
            inner=Path(temporary)/"result.json"
            flags=["--scratch",str(scratch),"--out",str(inner)]
            if args.ids:
                flags.extend(["--ids",",".join(args.ids)])
            if args.url:
                eval_v2_live.guard(args.url,scratch,args.externally_isolated)
                flags.extend(["--live-url",args.url,"--live-work-root",str(scratch),"--model",args.model,"--repeats",str(args.repeats)])
            if args.usd_per_million:
                flags.extend(["--usd-per-million",*map(str,args.usd_per_million)])
            if args.require_complete:
                flags.append("--require-complete")
            code=golden.main(flags)
            unchanged=freeze_inputs(scenario_v2.ROOT)["sha256"]==snapshot["sha256"]
            receipt=json.loads(inner.read_text(encoding="utf-8"))
            context_unchanged=comparison_unchanged()
            write(args.out,{"input_sha256":snapshot["sha256"],"input_unchanged":unchanged,
                            "evaluation_sha256":evaluation_fingerprint(snapshot),"comparison_context_sha256":comparison_digest,
                            "comparison_context_unchanged":context_unchanged,**receipt})
            return code if unchanged and context_unchanged else 2
    if args.action in {"l2-components","l4-components"}:
        lane="l2" if args.action=="l2-components" else "l4"
        rows=([dict(r,targets=r["component_targets"]) for r in data["l2"] if r["component_targets"]]
              if lane=="l2" else data["l4"])
        if args.ids:
            wanted=set(args.ids)
            rows=[r for r in rows if r["id"] in wanted]
            if {r["id"] for r in rows}!=wanted:p.error("unknown or unmapped component ID")
        with tempfile.TemporaryDirectory(prefix="pinproof-component-receipt-",dir=scratch) as temporary:
            inner=Path(temporary)/"result.json"
            code=scenario_v2_components.run(rows,scratch,inner,lane=lane)
            unchanged=freeze_inputs(scenario_v2.ROOT)["sha256"]==snapshot["sha256"]
            receipt=json.loads(inner.read_text(encoding="utf-8"))
            write(args.out,{"input_sha256":snapshot["sha256"],"input_unchanged":unchanged,**receipt})
            return code if unchanged else 2
    if not args.url:
        p.error("live lane requires dedicated --url")
    eval_v2_live.guard(args.url,scratch,args.externally_isolated)
    for url in args.fresh_memory_url+args.c07_memory_url:
        eval_v2_live.guard(url,scratch,args.externally_isolated)
    if args.action=="l2-live":
        rows={r["id"]:r for r in data["l2"]}
    elif args.action=="l3-live":
        rows={r["id"]:r for r in data["l3"]}
    elif args.action=="l4-live":
        rows={r["id"]:r for r in data["l4"]}
    else:
        rows={name:{} for name in eval_v2_live.PAIRS}
    requested=args.ids or list(rows)
    if set(requested)-set(rows) or len(requested)!=len(set(requested)):
        p.error("unknown or duplicate task IDs")
    embedding_config={key:os.environ.get(key) for key in
                      ("PINPROOF_EVAL_EMBEDDING_MODEL","PINPROOF_EVAL_EMBEDDING_BASE_URL")}
    config={"action":args.action,"input_sha256":snapshot["sha256"],"model":args.model,
            "seed":args.seed,"repeats":args.repeats,"requested":requested,"scratch":str(scratch),
            "url":args.url,"fault_url":args.fault_url,
            "fault_control_dir":str(args.fault_control_dir.resolve()) if args.fault_control_dir else None,
            "knowledge_kb_id":args.knowledge_kb_id,"fresh_memory_url":args.fresh_memory_url,
            "c07_memory_url":args.c07_memory_url,"usd_per_million":args.usd_per_million,
            "comparison_context_sha256":comparison_digest,
            "embedding_config_sha256":eval_v2_checkpoint.config_hash(embedding_config)}
    if args.resume_progress:
        checkpoint=args.resume_progress.resolve(strict=True)
        if not checkpoint.is_file() or not checkpoint.is_relative_to(scratch):
            p.error("checkpoint must be a regular file inside the specified scratch directory")
        try:
            attempts=eval_v2_checkpoint.load(checkpoint,config=config)
        except (ValueError,OSError,TypeError,KeyError) as exc:
            p.error("invalid or incompatible checkpoint: "+str(exc))
    else:
        attempts=[]
        checkpoint_dir=Path(tempfile.mkdtemp(prefix="pinproof-attempts-",dir=scratch))
        checkpoint=checkpoint_dir/"progress.json"
    eval_v2_checkpoint.save(checkpoint,config=config,attempts=attempts)
    print("checkpoint",str(checkpoint),flush=True)
    completed={(row["id"],row["attempt"]) for row in attempts}
    for id in requested:
        for attempt in range(args.repeats):
            if (id,attempt+1) in completed:
                continue
            seed=args.seed+attempt
            result={"id":id,"attempt":attempt+1,"fixture_seed":seed}
            eval_v2_checkpoint.save(checkpoint,config=config,attempts=attempts,in_flight=result)
            if args.action=="fixture-pairs":
                result.update(eval_v2_live.paired(id,args.url,scratch,args.model,seed,attested=True))
            elif args.action=="l3-live":
                if id=="C10":
                    from . import scenario_v2_c10
                    result.update(scenario_v2_c10.run_case(id,args.url,scratch,args.model,seed,attested=True))
                elif id in eval_v2_live.READY_COMPOSITES:
                    result.update(eval_v2_live.run_case(id,args.url,scratch,args.model,seed,attested=True))
                elif id in scenario_v2_integrated_mcp.IDS:
                    result.update(scenario_v2_integrated_mcp.run_case(id,args.url,scratch,args.model,seed,attested=True))
                elif id=="C11":
                    if not args.fault_url or not args.fault_control_dir or args.fault_url.rstrip("/").removesuffix("/api")==args.url.rstrip("/").removesuffix("/api"):
                        result.update(outcome="not_run",reason="separate synthetic device runtime required",full_agent_success=None)
                    else:
                        result.update(scenario_v2_device_live.run_case(id,args.fault_url,scratch,args.model,seed,control_dir=args.fault_control_dir,attested=True))
                elif id in scenario_v2_target_build.IDS:
                    result.update(scenario_v2_target_build.run_case(id,args.url,scratch,args.model,seed,attested=True))
                elif id in scenario_v2_stateful.IDS:
                    if id=="C07" and not args.c07_memory_url:
                        result.update(outcome="not_run",reason="requires fresh empty-memory instance per C07 attempt")
                    else:
                        url=args.c07_memory_url[attempt] if id=="C07" else args.url
                        result.update(scenario_v2_stateful.run_case(id,url,scratch,args.model,seed,attested=True))
                else:
                    result.update(outcome="not_run",reason="target compiler/device/MCP adapter missing")
            elif args.action=="l4-live":
                if id=="ST10":
                    if not args.fault_url or not args.fault_control_dir or args.fault_url.rstrip("/").removesuffix("/api")==args.url.rstrip("/").removesuffix("/api"):
                        result.update(outcome="not_run",reason="dedicated disconnect-observing backend required",full_agent_success=None)
                    else:
                        result.update(eval_v2_stream_live.run_case(id,args.fault_url,scratch,args.model,seed,control_dir=args.fault_control_dir,attested=True))
                elif id in eval_v2_server_fault_probes.IDS:
                    if not args.fault_url or not args.fault_control_dir or args.fault_url.rstrip("/").removesuffix("/api") == args.url.rstrip("/").removesuffix("/api"):
                        server={"outcome":"not_run","reason":"separate dedicated fault runtime and private control directory required","full_agent_success":None}
                    else:
                        server=eval_v2_server_fault_probes.run_case(id,args.fault_url,scratch,args.model,seed,control_dir=args.fault_control_dir,attested=True)
                    if id=="ST06":
                        missing=eval_v2_fixture_pressure.run_case(id,args.url,scratch,args.model,seed,attested=True)
                        result.update(eval_v2_full.combine_branches([server,missing]))
                    elif id=="ST04":
                        compression=eval_v2_advanced_probes.run_case(id,args.url,scratch,args.model,seed,attested=True)
                        result.update(eval_v2_full.combine_branches([server,compression]))
                    else:
                        result.update(server)
                    if args.fault_url and args.fault_control_dir:
                        if id=="ST16" and result["outcome"]=="probe_pass":
                            device=scenario_v2_device_live.run_case(id,args.fault_url,scratch,args.model,seed,control_dir=args.fault_control_dir,attested=True)
                            result["device_variants"]=device
                            result["runs"].extend(device.get("runs",[]))
                            result["failures"].extend(device.get("failures",[]))
                            result["wall_ms"]+=device.get("wall_ms",0)
                            if device["outcome"]!="probe_pass":result["outcome"]=device["outcome"]
                elif id in eval_v2_advanced_probes.PRESSURE_IDS:
                    result.update(eval_v2_advanced_probes.run_case(id,args.url,scratch,args.model,seed,attested=True))
                elif id in eval_v2_rag_probes.PRESSURE_IDS:
                    result.update(eval_v2_rag_probes.run_case(id,args.url,scratch,args.model,seed,attested=True))
                elif id in eval_v2_fixture_pressure.IDS:
                    result.update(eval_v2_fixture_pressure.run_case(id,args.url,scratch,args.model,seed,attested=True))
                elif id in PRESSURE_PROBES:
                    try:
                        result.update(PRESSURE_PROBES[id](args.url,scratch,args.model,attested=True))
                    except Exception as exc:
                        result.update(outcome="unavailable",reason="pressure adapter: "+type(exc).__name__,full_agent_success=None)
                else:
                    result.update(outcome="not_run",reason="pressure profile has no formal Agent adapter",
                                  full_agent_success=None)
            else:
                row=rows[id]
                probes=[]
                if row.get("state_live"):
                    if id in eval_v2_state_probes.MEMORY_IDS|eval_v2_lifecycle_probes.MEMORY_IDS|eval_v2_history_probes.MEMORY_IDS|eval_v2_memory_scope.MEMORY_IDS and not args.fresh_memory_url:
                        result.update(outcome="not_run",reason="requires dedicated L2 memory backend",full_agent_success=None)
                    elif id in eval_v2_memory_scope.IDS:
                        result.update(eval_v2_memory_scope.run_case(id,args.fresh_memory_url[attempt],scratch,args.model,seed,attested=True))
                    elif row.get("device_live"):
                        if not args.fault_url or not args.fault_control_dir or args.fault_url.rstrip("/").removesuffix("/api")==args.url.rstrip("/").removesuffix("/api"):
                            result.update(outcome="not_run",reason="separate synthetic device runtime required",full_agent_success=None)
                        else:
                            result.update(scenario_v2_device_live.run_case(id,args.fault_url,scratch,args.model,seed,control_dir=args.fault_control_dir,attested=True))
                    elif row.get("undo_live"):
                        result.update(eval_v2_undo_probe.run_case(id,args.url,scratch,args.model,seed,attested=True))
                    elif row.get("history_live"):
                        state_url=args.fresh_memory_url[attempt] if id in eval_v2_history_probes.MEMORY_IDS else args.url
                        result.update(eval_v2_history_probes.run_case(id,state_url,scratch,args.model,seed,attested=True))
                    elif row.get("hardware_live"):
                        if id=="W05":
                            if not args.fault_url or not args.fault_control_dir or args.fault_url.rstrip("/").removesuffix("/api")==args.url.rstrip("/").removesuffix("/api"):
                                result.update(outcome="not_run",reason="separate synthetic device runtime required",full_agent_success=None)
                            else:
                                result.update(eval_v2_hardware_probes.run_case(id,args.fault_url,scratch,args.model,seed,control_dir=args.fault_control_dir,attested=True))
                        else:
                            result.update(eval_v2_hardware_probes.run_case(id,args.url,scratch,args.model,seed,attested=True))
                    elif row.get("run_live"):
                        result.update(eval_v2_run_probes.run_case(id,args.url,scratch,args.model,seed,attested=True))
                    elif row.get("media_live"):
                        result.update(eval_v2_media_probes.run_case(id,args.url,scratch,args.model,seed,attested=True))
                    elif row.get("external_live"):
                        if not args.fault_url or not args.fault_control_dir or args.fault_url.rstrip("/").removesuffix("/api")==args.url.rstrip("/").removesuffix("/api"):
                            result.update(outcome="not_run",reason="separate external fixture runtime required",full_agent_success=None)
                        else:
                            result.update(eval_v2_external_probes.run_case(id,args.fault_url,scratch,args.model,seed,control_dir=args.fault_control_dir,attested=True))
                    elif row.get("lifecycle_live"):
                        state_url=args.fresh_memory_url[attempt] if id in eval_v2_lifecycle_probes.MEMORY_IDS else args.url
                        result.update(eval_v2_lifecycle_probes.run_case(id,state_url,scratch,args.model,seed,attested=True))
                    elif row.get("advanced_live"):
                        result.update(eval_v2_advanced_probes.run_case(id,args.url,scratch,args.model,seed,attested=True))
                    elif row.get("rag_live"):
                        result.update(eval_v2_rag_probes.run_case(id,args.url,scratch,args.model,seed,attested=True))
                    else:
                        state_url=args.fresh_memory_url[attempt] if id in eval_v2_state_probes.MEMORY_IDS else args.url
                        state=eval_v2_state_probes.run_case(id,state_url,scratch,args.model,seed,
                                                           attested=True,knowledge_kb_id=args.knowledge_kb_id)
                        result.update(state)
                    attempts.append(result)
                    eval_v2_checkpoint.save(checkpoint,config=config,attempts=attempts)
                    print(id,result["outcome"],flush=True)
                    continue
                for custom in row["custom_live"]:
                    try:
                        if custom=="E04":
                            probes.append(eval_v2_live.fallback_variants(args.url,scratch,args.model,seed,attested=True))
                        else:
                            probes.append(eval_v2_live.run_case(custom,args.url,scratch,args.model,seed,attested=True))
                    except Exception as exc:
                        probes.append({"id":custom,"outcome":"unavailable","reason":"adapter error: "+type(exc).__name__})
                for legacy in row["legacy_live"]:
                    if legacy=="T1-018" and not args.fresh_memory_url:
                        probes.append({"outcome":"not_run","reason":"requires fresh empty-memory instance per attempt"})
                        continue
                    if legacy in KNOWLEDGE_PROBES and not args.knowledge_kb_id:
                        probes.append({"outcome":"not_run","reason":"requires preflighted knowledge fixture"})
                        continue
                    try:
                        url=args.fresh_memory_url[attempt] if legacy=="T1-018" else args.url
                        r=run_live_case(legacy,base_url=url,work_root=scratch,model=args.model,
                                        attempt=attempt+1,knowledge_kb_id=args.knowledge_kb_id if legacy in KNOWLEDGE_PROBES else None)
                        state="unavailable" if r["error"].startswith("transport:") else "pass" if r["passed"] else "fail"
                        probes.append({**r,"outcome":state,"lane":"live"})
                    except Exception as exc:
                        probes.append({"outcome":"not_run","reason":"adapter exception: "+type(exc).__name__})
                result["probes"]=probes
                result.update(capability_v2.obligation_coverage(row,probes))
                result["failures"]=capability_v2.collect_failures(probes)
                first=next((p.get("first_failure") for p in probes if p.get("first_failure")),None)
                if first is not None:
                    result["first_failure"]=first
                bounded_failure=(row["id"] in capability_v2.BOUNDED_LIVE_ORACLES
                                 and any(p.get("lane")=="live" and p["outcome"]=="fail" for p in probes))
                result["full_agent_success"]=True if result["obligation_complete"] else False if bounded_failure else None
            attempts.append(result)
            eval_v2_checkpoint.save(checkpoint,config=config,attempts=attempts)
            print(id,result["outcome"],flush=True)
    unchanged=freeze_inputs(scenario_v2.ROOT)["sha256"]==snapshot["sha256"]
    context_unchanged=comparison_unchanged()
    receipt={"action":args.action,"model":args.model,"input_sha256":snapshot["sha256"],"input_unchanged":unchanged,
             "evaluation_sha256":evaluation_fingerprint(snapshot),"comparison_context_sha256":comparison_digest,
             "comparison_context_unchanged":context_unchanged,
             "capability_manifest_sha256":hashlib.sha256(CAP.read_bytes()).hexdigest(),
             "scenario_manifest_sha256":hashlib.sha256(scenario_v2.MANIFEST.read_bytes()).hexdigest(),
             "attempts":attempts,"counts":dict(Counter(r["outcome"] for r in attempts)),
             "seed_scope":"custom fixture and oracle generation only",
             "progress_receipt":str(checkpoint),
             **summarize_live(attempts,args.repeats,args.usd_per_million),
             "suite_wall_ms":round((time.perf_counter()-started)*1000,3)}
    write(args.out,receipt)
    print(json.dumps(receipt["counts"],ensure_ascii=False))
    if any(r["outcome"]=="fail" for r in attempts):return 1
    if not unchanged or not context_unchanged or all(r["outcome"] in {"unavailable","not_run","incomplete"} for r in attempts):return 2
    if args.require_complete and any(r["outcome"]!="pass" or r.get("full_agent_success") is not True for r in attempts):return 2
    return 0


if __name__=="__main__":
    raise SystemExit(main())
