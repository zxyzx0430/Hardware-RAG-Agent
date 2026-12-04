"""Materialize the remaining L3 public inputs; keep later turns/oracles private.

This is fixture preparation, not execution or independent acceptance.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import tempfile
from pathlib import Path
from .scenario_v2 import ROOT, HERE, validate, FIXTURES, prepare

PROTOCOLS = HERE/"scenario_v2_protocols.json"


def safe_relative(name):
    p=Path(name)
    if p.is_absolute() or not p.parts or any(x in {"..","."} for x in p.parts) or p.drive:
        raise ValueError("unsafe fixture path: "+name)
    return p


def load():
    data=json.loads(PROTOCOLS.read_text(encoding="utf-8"))
    cases=data["cases"]
    catalog={r["id"] for r in validate()["l3"]}
    ids=[r["id"] for r in cases]
    if len(set(ids))!=len(ids) or set(ids)&set(FIXTURES) or set(ids)|set(FIXTURES)!=catalog:
        raise ValueError("protocols and ready fixtures must partition L3 catalog")
    for row in cases:
        if not row["files"] or not row["turns"] or not row["oracle"] or not row["oracle"]["requires"]:
            raise ValueError("incomplete protocol "+row["id"])
        for name in list(row["files"])+list(row["copies"]):
            safe_relative(name)
        for src in row["copies"].values():
            path=ROOT/safe_relative(src)
            if not path.is_file() or not path.resolve().is_relative_to(ROOT):
                raise ValueError("missing reference: "+src)
        if row["id"]=="C11" and "simulated_only" not in row["files"]["device.json"]:
            raise ValueError("real flash forbidden")
    return cases


def export(case, root):
    root=Path(root).resolve()
    if root==ROOT or ROOT in root.parents:
        raise ValueError("fixture must be outside checkout")
    root.mkdir(parents=True, exist_ok=False)
    for name,content in case["files"].items():
        p=root/safe_relative(name)
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(content,encoding="utf-8")
    for name,source in case["copies"].items():
        p=root/safe_relative(name)
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_bytes((ROOT/safe_relative(source)).read_bytes())
    setup=case.get("host_setup",{})
    if "skill" in setup:
        skill=setup["skill"]
        p=root/safe_relative(skill["path"])
        p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text(skill["content"],encoding="utf-8")
    return root


def inventory(root):
    paths = sorted(root.rglob("*"))
    if any(p.is_symlink() for p in paths):
        raise ValueError("symlinks are not permitted in fixture inventory")
    return {p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in paths if p.is_file()}


def preflight(scratch):
    scratch=Path(scratch).resolve()
    if scratch==ROOT or ROOT in scratch.parents:
        raise ValueError("scratch outside checkout required")
    scratch.mkdir(parents=True,exist_ok=True)
    result=[]
    with tempfile.TemporaryDirectory(prefix="l3-preflight-",dir=scratch) as base:
        for case in FIXTURES:
            root=prepare(case,Path(base)/case)
            result.append({"id":case,"status":"prepared_verified_fixture","files":inventory(root)})
        for case in load():
            root=export(case,Path(base)/case["id"])
            actual=inventory(root)
            expected=set(case["files"])|set(case["copies"])
            if case.get("host_setup",{}).get("skill"):
                expected.add(case["host_setup"]["skill"]["path"])
            if set(actual)!=expected:
                raise AssertionError("unexpected public fixture artifacts")
            result.append({"id":case["id"],"status":"prepared_adapter_pending","files":actual,
                           "turns":len(case["turns"]),"required_adapter_evidence":case["oracle"]["requires"]})
    return {"suite":"L3-fixture-preflight","protocol_sha256":hashlib.sha256(PROTOCOLS.read_bytes()).hexdigest(),
            "cases":result,"full_agent_runs":0}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--prepare")
    p.add_argument("--root",type=Path)
    p.add_argument("--preflight",type=Path)
    p.add_argument("--out",type=Path)
    args=p.parse_args()
    cases={r["id"]:r for r in load()}
    if args.prepare:
        if not args.root: p.error("--root required")
        if args.prepare in FIXTURES:
            print(prepare(args.prepare,args.root))
        elif args.prepare in cases:
            print(export(cases[args.prepare],args.root))
        else:
            p.error("unknown scenario ID")
    elif args.preflight:
        report=preflight(args.preflight)
        if args.out:
            args.out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps({"cases":len(report["cases"]),"full_agent_runs":0,
                          "status_counts":{k:sum(r["status"]==k for r in report["cases"]) for k in ("prepared_verified_fixture","prepared_adapter_pending")}},ensure_ascii=False))
    else:
        print("Protocol validation OK:",len(cases),"pending adapters")
    return 0


if __name__=="__main__":
    raise SystemExit(main())
