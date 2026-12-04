"""Orchestration for isolated L4 adapters; no product fault hooks are installed here.

An adapter is supplied by the experiment owner.  A fixture adapter can exercise
this code, but must never be reported as a real Agent experiment.  Artifact
hashes attest to retained bytes, not to the truth of the observation.
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path

from .eval_v2_pressure import PROFILES, audit_pair


def _artifact(root, ref):
    """Resolve a pre-existing regular evidence file within the private root."""
    if not isinstance(ref, str) or not ref:
        raise ValueError("missing evidence artifact")
    path = (root / ref).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("evidence artifact outside evidence root")
    return {"path": ref, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def run_pair(case_id, adapter, evidence_root, *, isolated=False):
    """Run baseline -> arm -> treatment -> disarm -> recovery on an adapter.

    Adapter methods: reset(phase), run(phase, state), arm(state), disarm(state),
    verify(phase, state, run), injection_receipt(state), resources(phase, run).
    reset creates a fresh state; recovery deliberately reuses treatment state.
    run returns a context, state_id and timestamp accepted by audit_pair.
    verify returns passed and evidence_ref; injection_receipt is audit_pair's
    injection structure; resources returns wall_ms, token_count and evidence_ref.
    All evidence refs must name distinct retained files under evidence_root.

    The adapter controls real fault points and the independent oracle; this
    orchestration cannot prove their semantics.  No adapter is enabled by this
    module and fixture evidence never grants formal Agent success.
    """
    if case_id not in PROFILES:
        raise ValueError("unknown pressure profile")
    if isolated is not True:
        raise ValueError("disposable external isolation must be confirmed")
    root = Path(evidence_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("evidence root must be a directory")
    normal_state = adapter.reset("normal")
    normal = adapter.run("normal", normal_state)
    normal["verification"] = adapter.verify("normal", normal_state, normal)
    normal_resource = adapter.resources("normal", normal)
    treatment_state = adapter.reset("treatment")
    try:
        adapter.arm(treatment_state)
        treatment = adapter.run("treatment", treatment_state)
        injection = adapter.injection_receipt(treatment_state)
        treatment["verification"] = adapter.verify("treatment", treatment_state, treatment)
        treatment_resource = adapter.resources("treatment", treatment)
    finally:
        # arm can fail after partially changing the environment.
        adapter.disarm(treatment_state)
    recovery = adapter.run("recovery", treatment_state)
    recovery["verification"] = adapter.verify("recovery", treatment_state, recovery)
    recovery_resource = adapter.resources("recovery", recovery)
    phases = (normal, treatment, recovery)
    resources = (normal_resource, treatment_resource, recovery_resource)
    audit = audit_pair(case_id, *phases, injection)
    errors = audit["errors"]
    artifacts = []
    refs = []
    for phase, resource in zip(phases, resources):
        refs.append((phase.get("verification") or {}).get("evidence_ref"))
        if not isinstance(resource, dict):
            errors.append("missing resource measurements")
            refs.append(None)
            continue
        refs.append(resource.get("evidence_ref"))
        for key in ("wall_ms", "token_count"):
            value = resource.get(key)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                errors.append("invalid resource measurement: " + key)
    refs.append(injection.get("receipt_ref"))
    if any(not isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs):
        errors.append("phase, resource and injection evidence must be separate artifacts")
    for ref in refs:
        try:
            artifacts.append(_artifact(root, ref))
        except (OSError, ValueError, TypeError):
            errors.append("missing or invalid evidence artifact")
    if errors:
        audit["status"] = "invalid_evidence"
    return {"id": case_id, "audit": audit, "normal": normal,
            "treatment": treatment, "recovery": recovery, "injection": injection,
            "resources": dict(zip(("normal", "treatment", "recovery"), resources)),
            "artifacts": artifacts, "adapter_kind": getattr(adapter, "kind", "unknown"),
            "full_agent_success": None}
