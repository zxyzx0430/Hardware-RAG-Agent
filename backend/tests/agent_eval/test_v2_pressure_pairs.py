"""Exercise orchestration using fixture adapters only, without model calls."""
import pytest

from . import eval_v2_pressure as pressure
from .eval_v2_pressure_pairs import run_pair


class FixtureAdapter:
    kind = "fixture"

    def __init__(self, root):
        self.root = root
        self.armed = False
        self.injected = 0
        self.calls = []

    def evidence(self, name):
        (self.root / name).write_text(name, encoding="utf-8")
        return name

    def reset(self, phase):
        self.calls.append("reset:" + phase)
        return phase

    def arm(self, state):
        self.calls.append("arm")
        self.armed = True

    def disarm(self, state):
        self.calls.append("disarm")
        self.armed = False

    def run(self, phase, state):
        self.calls.append("run:" + phase)
        if self.armed:
            self.injected += 1
        return {"state_id": state, "timestamp": {"normal": 1, "treatment": 2, "recovery": 3}[phase],
                "context": {key: "fixed" for key in pressure.FAIR_FIELDS}}

    def verify(self, phase, state, run):
        return {"passed": True, "evidence_ref": self.evidence(phase + "-verifier")}

    def injection_receipt(self, state):
        return {"target": "fixture", "receipt_ref": self.evidence("injection"),
                "selected": 1, "injected": self.injected, "observed": self.injected == 1}

    def resources(self, phase, run):
        return {"wall_ms": 1, "token_count": 2, "evidence_ref": self.evidence(phase + "-resources")}


@pytest.mark.parametrize("case", sorted(pressure.PROFILES))
def test_pair_fixture_does_not_claim_agent_success(case, tmp_path):
    adapter = FixtureAdapter(tmp_path)
    result = run_pair(case, adapter, tmp_path, isolated=True)
    assert result["audit"]["status"] == "evidence_consistent"
    assert result["full_agent_success"] is None
    assert len(result["artifacts"]) == 7
    assert adapter.calls == ["reset:normal", "run:normal", "reset:treatment", "arm", "run:treatment", "disarm", "run:recovery"]


def test_bad_artifact_and_missing_resource_are_not_valid(tmp_path):
    adapter = FixtureAdapter(tmp_path)
    adapter.resources = lambda phase, run: {"wall_ms": float("nan"), "token_count": None, "evidence_ref": "../outside"}
    result = run_pair("ST01", adapter, tmp_path, isolated=True)
    assert result["audit"]["status"] == "invalid_evidence"
    assert any("resource" in error for error in result["audit"]["errors"])


def test_fault_disarmed_if_treatment_crashes(tmp_path):
    adapter = FixtureAdapter(tmp_path)
    original = adapter.run
    def fail(phase, state):
        if phase == "treatment":
            raise RuntimeError("synthetic")
        return original(phase, state)
    adapter.run = fail
    with pytest.raises(RuntimeError):
        run_pair("ST06", adapter, tmp_path, isolated=True)
    assert not adapter.armed
    assert adapter.calls[-1] == "disarm"


def test_requires_isolation(tmp_path):
    with pytest.raises(ValueError):
        run_pair("ST06", FixtureAdapter(tmp_path), tmp_path)
