"""Validate live environment prerequisites without launching any Agent tasks."""
from __future__ import annotations
import ipaddress
import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import httpx


def origin(url):
    p=urlsplit(url)
    try:address=ipaddress.ip_address(p.hostname or "")
    except ValueError:raise ValueError("literal loopback origin required") from None
    if (p.scheme!="http" or not address.is_loopback or p.username or p.password or p.query or p.fragment
            or p.path.rstrip("/") not in {"","/api"} or p.port is None or p.port<1024):
        raise ValueError("literal loopback HTTP origin with dedicated port required")
    # IPv4 and IPv6 loopback on the same port may refer to one dual-stack
    # listener. Conservatively require different ports for every instance.
    return p.port


def instance_errors(primary,fault,memory,c07):
    values=[u for u in (primary,fault,*memory,*c07) if u]
    errors=[]
    ports=[]
    for u in values:
        try:ports.append(origin(u))
        except ValueError:errors.append("invalid dedicated backend origin")
    if len(set(ports))!=len(ports):
        errors.append("backend instances share a loopback port; aliases are not independent runtimes")
    return list(dict.fromkeys(errors))


def image_receipt(image):
    try:
        p=subprocess.run(["docker","image","inspect",image],capture_output=True,timeout=15,check=False)
        if p.returncode:raise ValueError("pinned image missing locally")
        records=json.loads(p.stdout)
        if not isinstance(records,list) or len(records)!=1 or records[0].get("Id")!=image or records[0].get("Os")!="linux":
            raise ValueError("pinned image identity or operating system mismatch")
        row=records[0]
        return {"id":row["Id"],"os":row["Os"],"architecture":row.get("Architecture"),
                "size_bytes":row.get("Size")}
    except (OSError,subprocess.TimeoutExpired,TypeError,KeyError,ValueError):
        raise ValueError("pinned offline Linux target image not verified locally") from None


def firmware_smoke_receipt(image, path, *, forbidden_roots=(), sdk_identity=None):
    """Require recorded target builds against the same immutable image."""
    from . import scenario_v2_target_build as target
    try:
        path=Path(path).resolve(strict=True)
        if any(path.is_relative_to(Path(root).resolve()) for root in forbidden_roots if root is not None):
            raise ValueError("target smoke evidence must remain outside candidate workspace")
        report=json.loads(path.read_text(encoding="utf-8"))
        cases=report["cases"]
        if (report.get("image")!=image or report.get("sdk")!=sdk_identity or report.get("network")!="none"
                or type(report.get("model_runs")) is not int or report.get("model_runs")!=0 or report.get("physical_device") is not None
                or report.get("passed") is not True or not isinstance(cases,list)):
            raise ValueError("invalid target smoke report")
        if len(cases)!=len(target.IDS) or {r["id"] for r in cases}!=set(target.IDS):
            raise ValueError("incomplete target smoke report")
        for row in cases:
            reference=row["reference"]
            if (row.get("reference_pass") is not True or reference.get("image")!=image or reference.get("sdk")!=sdk_identity
                    or target.grade(reference)!="pass" or not target.toolchain_evidence(reference)):
                raise ValueError("target reference build not verified")
        initial=next(r["initial"] for r in cases if r["id"]=="C05")
        if initial.get("image")!=image or initial.get("sdk")!=sdk_identity or initial.get("build",{}).get("exit_code") in (None,0):
            raise ValueError("broken fixture control missing")
        return report
    except (OSError,TypeError,KeyError,ValueError,AttributeError,StopIteration):
        raise ValueError("verified target toolchain smoke receipt required") from None


def fault_receipt(url,control,scratch):
    origin(url)
    control=Path(control).resolve()
    scratch=Path(scratch).resolve()
    if not control.is_dir() or control.is_relative_to(scratch) or scratch.is_relative_to(control):
        raise ValueError("fault control must be separate from candidate scratch")
    if any((control/name).exists() for name in ("active.json","driver.lock")):
        raise ValueError("fault runtime already active")
    ready=json.loads((control/"ready.json").read_text(encoding="utf-8"))
    if not ready.get("runtime_id") or ready.get("simulated_runner_entrypoints") is not True:
        raise ValueError("fault runtime receipt missing identity")
    # Only called after explicit dedicated-runtime attestation.
    with httpx.Client(trust_env=False,timeout=5) as client:
        response=client.get(url.rstrip("/").removesuffix("/api")+"/api/pinproof-eval-fault-runtime")
        response.raise_for_status()
        if response.json()!=ready:raise ValueError("fault runtime live identity mismatch")
    return ready
