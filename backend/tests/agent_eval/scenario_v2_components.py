"""Run L4 component evidence in a fresh copy; never claim Agent fault recovery."""
from __future__ import annotations
import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from collections import Counter

from . import golden
from .scenario_v2 import validate, MANIFEST, ROOT


def read_results(path):
    rows = []
    if path.is_file():
        for node in ET.parse(path).iter("testcase"):
            file = node.get("file", "").replace("\\", "/")
            name = node.get("name", "")
            module = Path(file).with_suffix("").as_posix().replace("/", ".")
            parent = node.get("classname", "").removeprefix(module).strip(".").replace(".", "::")
            target = "::".join(x for x in (file, parent, name.partition("[")[0]) if x)
            error = next((node.find(k) for k in ("failure", "error", "skipped") if node.find(k) is not None), None)
            status = error.tag if error is not None else "pass"
            rows.append({"file": file, "target": target, "name": name, "status": status,
                         "seconds": float(node.get("time", 0)), "detail": "" if error is None else error.get("message", "")})
    return rows


def selectors(cases):
    targets = sorted({target for case in cases for target in case["targets"]})
    files = {t for t in targets if "::" not in t}
    return [t for t in targets if "::" not in t or t.split("::")[0] not in files]


def matches(row, target):
    if "::" in target:
        return row["target"] == target
    return row["file"] == target


def summarize(cases, rows, rc):
    report = []
    for case in cases:
        missing = [t for t in case["targets"] if not any(matches(r, t) for r in rows)]
        selected = [r for r in rows if any(matches(r, t) for t in case["targets"])]
        counts = dict(Counter(r["status"] for r in selected))
        status = ("fail" if counts.get("failure") or counts.get("error") else
                  "incomplete" if missing or counts.get("skipped") or rc not in (0, 1) else
                  "pass")
        report.append({"id":case["id"], "component_status":status, "component_counts":counts,
                       "missing_targets":missing, "agent_pair_status":"not_run",
                       "checks":selected})
    return report


def run(cases, scratch_root, out, *, lane="l4"):
    scratch_root = scratch_root.resolve()
    if scratch_root == ROOT or ROOT in scratch_root.parents:
        raise ValueError("scratch must be outside the source checkout")
    scratch_root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="agent-"+lane+"-", dir=scratch_root))
    started = time.perf_counter()
    source_hash = golden._source_fingerprint()
    env = golden._runtime_env(scratch)
    env["OMP_NUM_THREADS"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "1"
    backend = golden._copy_isolated_backend(scratch)
    snapshot = backend/"tests/agent_eval"/("capability_v2.json" if lane=="l2" else "scenario_v2.json")
    snapshot_bytes = snapshot.read_bytes()
    snapshot_rows=json.loads(snapshot_bytes)["cases" if lane=="l2" else "l4"]
    if lane=="l2":
        snapshot_rows=[{**r,"targets":r["component_targets"]} for r in snapshot_rows]
    snapshot_cases = {r["id"]:r for r in snapshot_rows}
    if any(snapshot_cases.get(r["id"]) != r for r in cases):
        raise ValueError("component selection changed during isolated copy")
    selection_hash = hashlib.sha256(json.dumps(cases,sort_keys=True,ensure_ascii=False).encode("utf-8")).hexdigest()
    copy_ms = round((time.perf_counter()-started)*1000,3)
    xml = scratch / "component.xml"
    selected = selectors(cases)
    select_file = scratch / "selectors.txt"
    select_file.write_text("\n".join(selected), encoding="utf-8")
    entry = ("import sys,pyarrow,pytest; from pathlib import Path; "
             "raise SystemExit(pytest.main(sys.argv[2:] + Path(sys.argv[1]).read_text(encoding='utf-8').splitlines()))")
    cmd = [sys.executable, "-c", entry, str(select_file), "-p", "pytest_asyncio.plugin",
           "-p", "pytest_timeout", "-p", "no:cacheprovider", "-o", "junit_family=xunit1",
           "-o", "asyncio_mode=auto", "--timeout=120", "--timeout-method=thread",
           "--disable-warnings", "--basetemp", str(scratch/"pytest-temp"),
           "--junitxml", str(xml), "--tb=short", "-q"]
    test_started = time.perf_counter()
    rc = subprocess.run(cmd, cwd=backend, env=env, check=False).returncode
    test_ms = round((time.perf_counter()-test_started)*1000,3)
    rows = read_results(xml)
    data = {"suite":lane.upper()+"-component", "source_fingerprint":source_hash,
            "source_unchanged_during_run":source_hash == golden._source_fingerprint(),
            "manifest_sha256":hashlib.sha256(snapshot_bytes).hexdigest(),
            "selected_sha256":selection_hash,
            "scratch":str(scratch), "returncode":rc,
            "copy_ms":copy_ms, "pytest_ms":test_ms,
            "unique_component_tests":len(rows), "test_counts":dict(Counter(r["status"] for r in rows)),
            "cases":summarize(cases,rows,rc)}
    out.parent.mkdir(parents=True,exist_ok=True)
    out.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({k:v for k,v in data.items() if k!="cases"},ensure_ascii=False))
    for row in data["cases"]:
        print(row["id"],row["component_status"],row["component_counts"])
    return 0 if rc == 0 and data["source_unchanged_during_run"] and all(r["component_status"]=="pass" for r in data["cases"]) else 1


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ids",nargs="+")
    p.add_argument("--scratch",type=Path,required=True)
    p.add_argument("--out",type=Path,required=True)
    args=p.parse_args()
    cases=validate()["l4"]
    if args.ids:
        wanted=set(args.ids)
        cases=[c for c in cases if c["id"] in wanted]
        if {c["id"] for c in cases} != wanted:
            p.error("unknown pressure ID")
    return run(cases,args.scratch,args.out)


if __name__=="__main__":
    raise SystemExit(main())
